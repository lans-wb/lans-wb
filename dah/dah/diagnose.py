"""失败归因 → 确定性的根因候选排序 + 修复动作（OWNED BY teammate: knowledge）。

接口：
    diagnose_gate(report: dict | GateSummary) -> Diagnosis
    diagnose_text(text: str, *, context: str = "") -> Diagnosis
    repair_actions(diag: Diagnosis, *, attempt: int = 0) -> list[str]

输入来源：
1. guard 门禁报告（report["attribution"] / checks / reason / failed_checks）；
2. 原始 stderr/stdout 文本（编译错误、import error、pytest 失败、缺文件、超时）。

要求：
- 规则优先：错误类型 → 文件/模块/行号抽取 → 候选根因打分（0..1）+ 证据 id；
- candidates 每项 {location, score, reason, support:[ev...], contradict:[ev...]}，按 score 降序；
- suggested_actions 给可执行动作（例如 "重写 src/store.py", "创建缺失模块 util.py", "修复 import: ..."）；
- pending_checks 列出还需验证的假设（不假装已确定）；
- 三种典型输入必须有单测：compile_error / import_error / test_failure。

确定性约定：
- 同一输入永远得到同一输出（不读时间/随机数/文件系统）；
- 证据 id 由内容派生（`ev-cat-*` / `ev-file-*` / `ev-module-*` / `ev-test-*` / `ev-pkg-*` /
  `ev-missing-*` / `ev-gate-*` / `ev-snippet-*`），可在 evidence_chain 中回查；
- 分类覆盖：compile_error / import_error / test_failure / missing_file / timeout /
  dependency_missing / entry_failure / unknown（guard 的 entry_smoke_failure、entry_missing、
  install_failure 等类别会归一化到上述集合）。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .schemas import Diagnosis, GateSummary
from .util import clip, normalize_space, stable_hash

__all__ = [
    "CATEGORIES",
    "CATEGORY_CN",
    "diagnose_gate",
    "diagnose_text",
    "repair_actions",
]

#: 本模块对外承诺的归因类别（guard 的更细类别会映射到这里）。
CATEGORIES = (
    "compile_error",
    "import_error",
    "test_failure",
    "missing_file",
    "timeout",
    "dependency_missing",
    "entry_failure",
    "unknown",
)

CATEGORY_CN = {
    "compile_error": "编译/语法错误",
    "import_error": "导入失败",
    "test_failure": "测试失败",
    "missing_file": "文件缺失",
    "timeout": "执行超时",
    "dependency_missing": "依赖缺失",
    "entry_failure": "入口失败",
    "unknown": "未分类",
}

#: guard attribution 类别 → 本模块类别（未列出的按原值保留，取不到则 unknown）。
_GUARD_ALIASES = {
    "compile_error": "compile_error",
    "syntax_error": "compile_error",
    "import_error": "import_error",
    "integration_import_failure": "import_error",
    "test_failure": "test_failure",
    "tests_failure": "test_failure",
    "missing_file": "missing_file",
    "contract_missing_file": "missing_file",
    "timeout": "timeout",
    "dependency_missing": "dependency_missing",
    "install_failure": "dependency_missing",
    "entry_smoke_failure": "entry_failure",
    "entry_missing": "entry_failure",
    "entry_failure": "entry_failure",
    "unknown": "unknown",
}

# ---------------------------------------------------------------------------
# 信号词表（规则优先级 = 元组顺序；同一文本可命中多个信号，非首个进 contradict）
# ---------------------------------------------------------------------------
_TIMEOUT_HINTS = ("timed out", "timed_out", "timeout expired", "timeout error", "超时", "超过时限")
_DEP_HINTS = (
    "no matching distribution found",
    "could not find a version that satisfies",
    "could not install",
    "install failed",
    "failed to install",
    "failed building wheel",
    "is not installed",
    "dependency_missing",
    "missing_requirements",
    "install_failure",
)
_IMPORT_HINTS = (
    "modulenotfounderror",
    "no module named",
    "importerror",
    "cannot import name",
)
_COMPILE_HINTS = (
    "syntaxerror",
    "indentationerror",
    "taberror",
    "invalid syntax",
    "expected an indented block",
    "compile_error",
    "py_compile",
)
_TEST_HINTS = ("assertionerror", "error collecting", "failed", "test_failure", "pytest")
_ENTRY_HINTS = ("entry_smoke", "entry_missing", "入口", "--help", "entry smoke", "启动失败")
_MISSING_HINTS = (
    "filenotfounderror",
    "no such file or directory",
    "errno 2",
    "missing_file",
    "缺失文件",
    "文件不存在",
    "缺文件",
)

#: (类别, 关键词, 证据描述)
_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("timeout", _TIMEOUT_HINTS, "命中超时信号（timed out/timeout/超时）"),
    ("dependency_missing", _DEP_HINTS, "命中依赖缺失/安装失败信号（pip 报错）"),
    ("import_error", _IMPORT_HINTS, "命中导入失败信号（ModuleNotFoundError/ImportError）"),
    ("compile_error", _COMPILE_HINTS, "命中语法/编译错误信号（SyntaxError 等）"),
    ("test_failure", _TEST_HINTS, "命中测试失败信号（FAILED/AssertionError/pytest）"),
    ("entry_failure", _ENTRY_HINTS, "命中入口失败信号（入口冒烟/--help 非 0）"),
    ("missing_file", _MISSING_HINTS, "命中文件缺失信号（FileNotFoundError/Errno 2）"),
)

# ---------------------------------------------------------------------------
# 抽取规则（全部确定性正则，按“先具体后宽泛”排序后去重）
# ---------------------------------------------------------------------------
_RE_FILE_LINE = re.compile(r'File "([^"]+?\.(?:py|pyw))", line (\d+)')
_RE_PATH_LINE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_./\\-]*\.py):(\d+)")
_RE_BARE_PY = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_./\\-]*\.py)")
_RE_FAILED_TEST = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)", re.M)
_RE_MODULE = (
    re.compile(r"No module named ['\"]([A-Za-z0-9_.]+)['\"]"),
    re.compile(r"cannot import name ['\"]([A-Za-z0-9_]+)['\"] from ['\"]([A-Za-z0-9_.]+)['\"]"),
)
_RE_PACKAGE = (
    re.compile(r"No matching distribution found for ([A-Za-z0-9_.\-]+)"),
    re.compile(r"Could not find a version that satisfies the requirement ([A-Za-z0-9_.\-]+)"),
    re.compile(r"ERROR: ([A-Za-z0-9_.\-]+) is not installed"),
    re.compile(r"pip install ([A-Za-z0-9_.\-]+)"),
)
_RE_MISSING_PATH = (
    re.compile(r"(?:No such file or directory|FileNotFoundError|Errno 2)[^\n'\"]{0,20}['\"]([^'\"]+)['\"]"),
)
_RE_MISSING_LIST = re.compile(r"(?:缺失文件|缺文件|missing_file)[:：]\s*([^\n]+)")

#: guard/降级门禁的检查项名 → 归因类别（无 attribution.category 时兜底）。
_CHECK_NAME_CATEGORY = {
    "contract": "missing_file",
    "contract_files": "missing_file",
    "compile": "compile_error",
    "compileall": "compile_error",
    "install": "dependency_missing",
    "deps": "dependency_missing",
    "integration": "import_error",
    "import": "import_error",
    "pytest": "test_failure",
    "tests": "test_failure",
    "entry": "entry_failure",
    "entry_smoke": "entry_failure",
}
_RE_TEST_COUNT = re.compile(r"(\d+)\s+failed")
_RE_PASSED_COUNT = re.compile(r"(\d+)\s+passed")

#: 入口文件名约定（与 guard 的入口门禁一致）
_ENTRY_NAMES = ("main.py", "app.py", "cli.py", "__main__.py", "run.py")

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(value: str) -> str:
    """稳定 slug（用于证据 id）；不可 slug 时退回内容哈希。"""
    text = (value or "").strip().lower()
    if not text:
        return "empty"
    slug = _SLUG_RE.sub("-", text).strip("-")
    return (slug[:60] or stable_hash(text, length=8))


def _ev_file(path: str, line: int | None = None) -> str:
    return f"ev-file-{_slug(path)}" + (f"-{line}" if line else "")


def _ev_cat(category: str) -> str:
    return f"ev-cat-{category}"


def _ev_module(module: str) -> str:
    return f"ev-module-{_slug(module)}"


def _ev_test(test: str) -> str:
    return f"ev-test-{_slug(test)}"


def _ev_pkg(package: str) -> str:
    return f"ev-pkg-{_slug(package)}"


def _ev_missing(path: str) -> str:
    return f"ev-missing-{_slug(path)}"


def _ev_snippet(text: str) -> str:
    return f"ev-snippet-{stable_hash(text, length=8)}"


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _line_int(raw: str | None) -> int | None:
    try:
        value = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
    return value if value is not None and value > 0 else None


def _extract(text: str) -> dict[str, Any]:
    """从错误文本抽取文件/行号/模块/失败用例/缺失路径/计数。"""

    files: list[dict[str, Any]] = []

    def add_file(path: str, line: int | None = None) -> None:
        item = {"path": path.replace("\\", "/"), "line": line}
        if item not in files:
            files.append(item)

    for match in _RE_FILE_LINE.finditer(text):
        add_file(match.group(1), _line_int(match.group(2)))
    for match in _RE_PATH_LINE.finditer(text):
        add_file(match.group(1), _line_int(match.group(2)))
    for match in _RE_BARE_PY.finditer(text):
        add_file(match.group(1))

    tests: list[str] = []
    for match in _RE_FAILED_TEST.finditer(text):
        token = match.group(1).strip().rstrip(":")
        if token and token not in tests:
            tests.append(token)

    modules: list[str] = []
    symbols: list[str] = []
    for pattern in _RE_MODULE:
        for match in pattern.finditer(text):
            groups = [group for group in match.groups() if group]
            if not groups:
                continue
            if len(groups) >= 2:
                symbol, module = groups[0], groups[1]
                if symbol not in symbols:
                    symbols.append(symbol)
            else:
                module = groups[0]
            if module not in modules:
                modules.append(module)

    packages: list[str] = []
    for pattern in _RE_PACKAGE:
        for match in pattern.finditer(text):
            package = match.group(1).strip()
            if package and package not in packages:
                packages.append(package)

    missing: list[str] = []
    for pattern in _RE_MISSING_PATH:
        for match in pattern.finditer(text):
            path = match.group(1).strip()
            if path and path not in missing:
                missing.append(path)
    for match in _RE_MISSING_LIST.finditer(text):
        for token in re.split(r"[,，、;；\s]+", match.group(1)):
            path = token.strip().strip("'\"").strip()
            if path and path not in missing and any(char in path for char in (".", "/", "\\")):
                missing.append(path)

    failed_counts = [int(value) for value in _RE_TEST_COUNT.findall(text)]
    passed_counts = [int(value) for value in _RE_PASSED_COUNT.findall(text)]

    return {
        "files": files[:20],
        "tests": tests[:10],
        "modules": modules[:10],
        "symbols": symbols[:10],
        "packages": packages[:10],
        "missing": missing[:10],
        "failed_count": max(failed_counts) if failed_counts else 0,
        "passed_count": max(passed_counts) if passed_counts else 0,
    }


def _detect_signals(text: str) -> list[dict[str, str]]:
    """返回命中的类别信号（按规则优先级排序）。"""

    lowered = (text or "").lower()
    signals: list[dict[str, str]] = []
    for category, hints, description in _RULES:
        if any(hint in lowered for hint in hints):
            signals.append({"category": category, "evidence": _ev_cat(category), "desc": description})
    return signals


class _Evidence:
    """证据收集器：id → 描述（保序去重，便于断言 id 与描述一一对应）。"""

    def __init__(self) -> None:
        self._items: list[tuple[str, str]] = []

    def add(self, evidence_id: str, description: str) -> str:
        if not evidence_id:
            return ""
        if all(evidence_id != existing for existing, _ in self._items):
            self._items.append((evidence_id, description))
        return evidence_id

    def chain(self) -> list[str]:
        return [f"[{evidence_id}] {description}" for evidence_id, description in self._items]

    def ids(self) -> list[str]:
        return [evidence_id for evidence_id, _ in self._items]


def _symbol_of_file_name(path: str) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name or path


def _module_path(module: str) -> str:
    return module.replace(".", "/") + ".py"


def _split_location(location: str) -> tuple[str, int | None]:
    """把候选 location 拆成 (路径, 行号)；支持 `a.py:12` 与 `测试 id::用例`。"""

    text = (location or "").strip()
    match = re.match(r"^(?P<path>.+?\.pyw?):(?P<line>\d+)$", text)
    if match:
        return match.group("path"), _line_int(match.group("line"))
    return text, None


def _candidates(
    category: str,
    extracted: dict[str, Any],
    *,
    hint_files: Iterable[str] = (),
    hint_modules: Iterable[str] = (),
    gate_evidence: str = "",
    secondary: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], _Evidence]:
    """按类别生成根因候选（0..1 打分）并收集证据链。"""

    evidence = _Evidence()
    contradict = [evidence_id for evidence_id in secondary if evidence_id]
    candidates: list[dict[str, Any]] = []

    parsed_files = [item for item in extracted.get("files", []) if item.get("path")]
    gate_file_list = [str(item).replace("\\", "/") for item in hint_files if item]
    gate_module_list = [str(item) for item in hint_modules if item]
    modules = _unique(gate_module_list + list(extracted.get("modules", [])))
    tests = list(extracted.get("tests", []))
    packages = list(extracted.get("packages", []))
    missing = list(extracted.get("missing", []))

    def add_candidate(location: str, score: float, reason: str, support: list[str]) -> None:
        candidates.append(
            {
                "location": location,
                "score": round(max(0.0, min(1.0, float(score))), 2),
                "reason": reason,
                "support": [evidence_id for evidence_id in support if evidence_id],
                "contradict": list(contradict),
            }
        )

    def file_support(path: str, line: int | None = None) -> list[str]:
        ids = [evidence.add(_ev_file(path, line), f"错误位置：{path}" + (f":{line}" if line else ""))]
        if gate_evidence:
            ids.append(evidence.add(gate_evidence, "guard 门禁归因提供的文件证据"))
        return ids

    def unique_paths(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        for item in items:
            path = str(item.get("path") or "")
            if path and path not in seen:
                seen.add(path)
                result.append(item)
        return result

    parsed_files = unique_paths(parsed_files)

    if category == "compile_error":
        for index, item in enumerate(parsed_files[:3]):
            path, line = item["path"], item.get("line")
            location = f"{path}:{line}" if line else path
            score = 0.92 if index == 0 and line else (0.85 if index == 0 else 0.6)
            reason = f"语法错误定位到 {location}" if line else f"{path} 出现在编译错误输出中"
            add_candidate(location, score, reason, file_support(path, line))
    elif category == "import_error":
        for index, module in enumerate(modules[:3]):
            module_path = _module_path(module)
            support = [
                evidence.add(_ev_module(module), f"无法导入模块：{module}"),
                evidence.add(_ev_file(module_path), f"按模块名推出的候选文件：{module_path}"),
            ]
            score = 0.9 if index == 0 else 0.78
            add_candidate(module_path, score, f"模块 {module} 无法导入（缺失或路径错误）", support)
        for index, item in enumerate(parsed_files[:2]):
            path = item["path"]
            score = 0.7 if index == 0 else 0.55
            add_candidate(path, score, f"{path} 中的 import 语句触发失败", file_support(path, item.get("line")))
        if not candidates:
            support = [evidence.add(_ev_cat(category), "命中导入失败信号")]
            add_candidate("（未定位模块）", 0.35, "有导入失败信号，但未解析到模块名/文件", support)
    elif category == "test_failure":
        for index, test in enumerate(tests[:5]):
            test_file = test.split("::", 1)[0]
            support = [evidence.add(_ev_test(test), f"失败用例：{test}")]
            if test_file and test_file.endswith(".py"):
                support.append(evidence.add(_ev_file(test_file), f"失败用例所在文件：{test_file}"))
            score = 0.9 if index == 0 else 0.78
            add_candidate(test, score, f"失败用例：{test}", support)
        for index, item in enumerate(parsed_files[:2]):
            path = item["path"]
            score = 0.62 if index == 0 else 0.5
            add_candidate(path, score, f"{path} 出现在失败用例输出中", file_support(path, item.get("line")))
        if not candidates:
            support = [evidence.add(_ev_cat(category), "命中测试失败信号")]
            if extracted.get("failed_count"):
                evidence.add(
                    f"ev-test-count-{extracted['failed_count']}",
                    f"pytest 统计：{extracted['failed_count']} failed / {extracted.get('passed_count', 0)} passed",
                )
            add_candidate("（未定位失败用例）", 0.4, "存在测试失败信号，但未解析到具体用例", support)
    elif category == "missing_file":
        for index, path in enumerate(missing[:5]):
            support = [evidence.add(_ev_missing(path), f"文件缺失：{path}")]
            score = 0.92 if index == 0 else 0.8
            add_candidate(path, score, f"文件缺失：{path}", support)
        for index, item in enumerate(parsed_files[:2]):
            path = item["path"]
            score = 0.55 if index == 0 else 0.45
            add_candidate(path, score, f"{path} 出现在缺少文件的错误输出中", file_support(path, item.get("line")))
        if not candidates:
            support = [evidence.add(_ev_cat(category), "命中文件缺失信号")]
            add_candidate("（未定位缺失文件）", 0.35, "有文件缺失信号，但未解析到具体路径", support)
    elif category == "dependency_missing":
        for index, package in enumerate(packages[:5]):
            support = [evidence.add(_ev_pkg(package), f"缺失/安装失败依赖：{package}")]
            score = 0.9 if index == 0 else 0.78
            add_candidate(package, score, f"依赖缺失或安装失败：{package}", support)
        for module in modules[:2]:
            support = [evidence.add(_ev_module(module), f"无法导入模块：{module}（可能是第三方依赖）")]
            add_candidate(_module_path(module), 0.72, f"模块 {module} 无法导入，可能是未声明的第三方依赖", support)
        if not candidates:
            support = [evidence.add(_ev_cat(category), "命中依赖缺失信号")]
            add_candidate("（未定位依赖名）", 0.4, "依赖缺失但未解析到包名；检查 requirements.txt", support)
    elif category == "timeout":
        for index, item in enumerate(parsed_files[:3]):
            path = item["path"]
            score = 0.6 if index == 0 else 0.45
            add_candidate(path, score, f"{path} 在超时前的输出中出现", file_support(path, item.get("line")))
        if not candidates:
            support = [evidence.add(_ev_cat(category), "命中超时信号")]
            add_candidate("（未定位执行命令）", 0.35, "执行超时，但输出中没有可定位的文件", support)
    elif category == "entry_failure":
        entry_files = [path for path in gate_file_list if _symbol_of_file_name(path) in _ENTRY_NAMES]
        entry_files += [item["path"] for item in parsed_files if _symbol_of_file_name(item["path"]) in _ENTRY_NAMES]
        entry_files += [path for path in missing if _symbol_of_file_name(path) in _ENTRY_NAMES]
        entry_files = _unique(entry_files)
        for index, path in enumerate(entry_files[:3]):
            support = [evidence.add(_ev_file(path), f"入口文件：{path}")]
            if gate_evidence:
                support.append(evidence.add(gate_evidence, "guard 门禁归因提供的入口证据"))
            score = 0.9 if index == 0 else 0.75
            add_candidate(path, score, f"入口 {path} 执行失败（--help/启动未返回 0）", support)
        for index, item in enumerate(parsed_files[:2]):
            path = item["path"]
            if path in entry_files:
                continue
            score = 0.5 if index == 0 else 0.4
            add_candidate(path, score, f"{path} 出现在入口失败输出中", file_support(path, item.get("line")))
        if not candidates:
            support = [evidence.add(_ev_cat(category), "命中入口失败信号")]
            add_candidate("main.py", 0.5, "入口检查失败但未解析到入口文件（按约定入口 main.py 处理）", support)
    else:  # unknown
        for index, item in enumerate(parsed_files[:2]):
            path = item["path"]
            score = 0.4 if index == 0 else 0.3
            add_candidate(path, score, f"{path} 出现在错误输出中，但无法确认根因", file_support(path, item.get("line")))
        if not candidates:
            support = [evidence.add(_ev_cat("unknown"), "未命中任何已知错误类别规则")]
            add_candidate("（未定位）", 0.2, "错误类别未知，缺少可解析的 traceback/文件信息", support)

    # guard 归因指向的文件即使文本里没解析到，也作为候选补进来（不丢证据）。
    known_paths: set[str] = set()
    for candidate in candidates:
        candidate_path, _candidate_line = _split_location(str(candidate.get("location", "")))
        known_paths.add(candidate_path)
    for path in gate_file_list:
        if path in known_paths:
            continue
        support = [evidence.add(_ev_file(path), f"guard 归因指向：{path}")]
        if gate_evidence:
            support.append(evidence.add(gate_evidence, "guard 门禁归因证据"))
        add_candidate(path, 0.8, "guard 门禁归因指向该文件", support)
        known_paths.add(path)

    # 同一位置只保留最高分候选（避免“缺失文件”与“普通文件”候选重复）
    deduped: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = str(candidate.get("location", ""))
        previous = deduped.get(key)
        if previous is None or float(candidate["score"]) > float(previous["score"]):
            deduped[key] = candidate
    candidates = list(deduped.values())

    candidates.sort(key=lambda item: (-float(item["score"]), str(item["location"])))
    return candidates[:6], evidence


def _primary_location(candidates: list[dict[str, Any]]) -> tuple[str, int | None]:
    if not candidates:
        return "", None
    return _split_location(str(candidates[0].get("location", "")))


def _suggested_actions(category: str, candidates: list[dict[str, Any]], extracted: dict[str, Any]) -> list[str]:
    """类别 → 立即可执行动作（只依据已抽取证据，不猜文件内容）。"""

    location, line = _primary_location(candidates)
    modules = list(extracted.get("modules", []))
    tests = list(extracted.get("tests", []))
    packages = list(extracted.get("packages", []))
    missing = list(extracted.get("missing", []))
    files = [str(item.get("path")) for item in extracted.get("files", []) if item.get("path")]

    if category == "compile_error":
        target = location or (files[0] if files else "")
        if not target:
            return ["运行 python -m compileall -q . 定位语法错误文件", "修复后重跑失败命令确认编译通过"]
        where = f"{target}（第 {line} 行附近）" if line else target
        return [f"修复 {where}的语法错误，保持原有函数/类签名不变", f"运行 python -m py_compile {target} 验证语法"]
    if category == "import_error":
        actions: list[str] = []
        if modules:
            module = modules[0]
            importer = files[0] if files else ""
            if importer:
                actions.append(f"修复 {importer} 中的导入：模块 {module} 不可导入")
            actions.append(f"创建缺失模块 {_module_path(module)}（若属项目内）；若为第三方依赖则在 requirements.txt 声明 {module}")
            actions.append(f"用 python -c \"import {module}\" 逐个验证导入")
            return actions
        return ["用 pytest --collect-only 或 python -c \"import 模块\" 定位失败导入", "修复后重跑集成 import 门禁"]
    if category == "test_failure":
        actions = []
        if tests:
            test = tests[0]
            test_file = test.split("::", 1)[0]
            actions.append(f"修复实现以通过失败用例：{test}")
            if test_file.endswith(".py"):
                actions.append(f"运行 pytest {test_file} -q 复现并收敛断言差异")
        else:
            actions.append("运行 pytest -x 复现首个失败用例")
        if extracted.get("failed_count"):
            actions.append(f"逐条处理 {extracted['failed_count']} 个失败用例（禁止改测试/跳过测试）")
        return actions
    if category == "missing_file":
        target = missing[0] if missing else location
        if target:
            return [f"创建缺失文件 {target}（按契约骨架 + 必需符号）", "创建后重跑门禁检查文件是否存在"]
        return ["对照契约文件清单确认缺失路径", "创建骨架文件后重跑门禁"]
    if category == "timeout":
        scope = files[0] if files else "单测试/单文件"
        return [f"缩小执行范围后复跑：{scope}", "排查死循环、阻塞网络调用、大文件 I/O；修复后重跑门禁"]
    if category == "dependency_missing":
        if packages:
            package = packages[0]
            return [f"在 requirements.txt 声明依赖 {package}", f"安装依赖后重跑门禁：pip install {package}"]
        if modules:
            module = modules[0]
            return [f"确认 {module} 是否为第三方依赖：pip show {module}", f"若为项目内模块则创建 {_module_path(module)}，否则在 requirements.txt 声明"]
        return ["检查 requirements.txt 并补齐缺失依赖", "在干净环境重装后重跑安装门禁"]
    if category == "entry_failure":
        entry = location if location.endswith(".py") else (files[0] if files else "main.py")
        return [f"修复入口 {entry}：确保 python {entry} --help 返回码 0", "检查入口的语法/import/argparse 后重跑入口门禁"]
    return ["重跑失败命令并保存完整 stdout/stderr 到日志", "基于完整 traceback 重新归因"]


def _pending_checks(category: str, candidates: list[dict[str, Any]], extracted: dict[str, Any]) -> list[str]:
    """列出还需人工/工具验证的假设（不假装已确定）。"""

    location, _line = _primary_location(candidates)
    checks: list[str] = []
    if category == "compile_error":
        checks.append(f"确认 {location or '目标文件'} 是否为唯一语法错误位置（python -m compileall -q .）")
        checks.append("确认修复没有改变对外接口（对照契约符号表）")
    elif category == "import_error":
        modules = list(extracted.get("modules", []))
        if modules:
            checks.append(f"确认 {modules[0]} 是项目内模块还是第三方依赖（python -c \"import {modules[0]}\" / pip show {modules[0]}）")
        checks.append("确认 import 修复后集成 import 门禁全部通过")
    elif category == "test_failure":
        tests = list(extracted.get("tests", []))
        if tests:
            checks.append(f"确认失败用例在本地可复现（pytest {tests[0].split('::', 1)[0]} -q）")
        checks.append("确认失败是实现问题而非测试期望过期（禁止通过改测试绕过）")
    elif category == "missing_file":
        checks.append(f"确认 {location or '缺失文件'} 是否应由计划任务生成（对照契约文件清单）")
        checks.append("确认没有依赖该文件的遗留 import（避免补文件后仍失败）")
    elif category == "timeout":
        checks.append("确认超时是性能问题还是外部阻塞（缩小范围复跑并计时）")
        checks.append("确认超时预算与测试规模匹配（单测/集成分开计时）")
    elif category == "dependency_missing":
        packages = list(extracted.get("packages", []))
        if packages:
            checks.append(f"确认干净环境确实缺少 {packages[0]}（pip show {packages[0]}）")
        checks.append("确认 requirements.txt 与代码实际 import 一致")
    elif category == "entry_failure":
        checks.append(f"确认入口命令与契约约定一致（python {location or 'main.py'} --help）")
        checks.append("确认入口能同时覆盖 --help 与正常执行路径")
    else:
        checks.append("收集完整 traceback 与复现命令后重新归因")
        checks.append("确认失败是否由环境差异（解释器/工作目录）引起")
    checks.append("修复后重跑同一门禁，确认归因类别消失")
    return _unique(checks)


def _diagnose(
    text: str,
    *,
    context: str = "",
    hint_category: str = "",
    hint_files: Iterable[str] = (),
    hint_modules: Iterable[str] = (),
    gate_evidence: str = "",
    gate_desc: str = "",
) -> Diagnosis:
    """核心归因：规则分类 → 证据抽取 → 候选打分 → 动作/待验证。"""

    raw_text = text or ""
    cleaned = normalize_space(raw_text)

    if not cleaned:
        return Diagnosis(
            category="unknown",
            candidates=[],
            evidence_chain=[f"[{_ev_cat('unknown')}] 输入为空：没有可归因的失败输出"],
            pending_checks=["提供失败命令的 stderr/stdout（或门禁报告）后重试"],
            suggested_actions=["重跑失败命令并保存完整输出"],
            detail="输入为空，无法归因",
            confidence=0.0,
        )

    signals = _detect_signals(cleaned)
    signal_categories = [signal["category"] for signal in signals]
    override = _GUARD_ALIASES.get(str(hint_category or "").strip(), "")
    category = override if override else (signal_categories[0] if signal_categories else "unknown")
    if category not in CATEGORIES:
        category = "unknown"

    extracted = _extract(cleaned)

    evidence = _Evidence()
    category_evidence = evidence.add(_ev_cat(category), f"归因类别：{CATEGORY_CN.get(category, category)}（{category}）")
    for signal in signals:
        if signal["category"] != category:
            evidence.add(signal["evidence"], f"次要失败信号：{signal['desc']}（{signal['category']}）")
    secondary = [signal["evidence"] for signal in signals if signal["category"] != category]

    candidates, more_evidence = _candidates(
        category,
        extracted,
        hint_files=hint_files,
        hint_modules=hint_modules,
        gate_evidence=gate_evidence,
        secondary=secondary,
    )
    for evidence_id, description in _parse_chain(more_evidence.chain()):
        evidence.add(evidence_id, description)

    if gate_evidence:
        evidence.add(gate_evidence, gate_desc or "guard 门禁失败证据")

    if not candidates:
        candidates = [
            {
                "location": "（未定位）",
                "score": 0.2,
                "reason": "未解析到可定位的候选",
                "support": [category_evidence],
                "contradict": secondary,
            }
        ]

    snippet = clip(cleaned, 240)
    evidence.add(_ev_snippet(cleaned), f"原始失败输出片段：{snippet}")
    if context:
        evidence.add(_ev_snippet(f"context:{context}"), f"调用方上下文：{clip(normalize_space(context), 200)}")

    top_score = float(candidates[0]["score"]) if candidates else 0.0
    if category == "unknown":
        confidence = 0.3
    elif top_score >= 0.8:
        confidence = 0.88
    elif top_score >= 0.5:
        confidence = 0.7
    else:
        confidence = 0.5

    location, _line = _primary_location(candidates)
    if category == "unknown" and not extracted["files"] and not extracted["modules"]:
        detail = "未分类：未命中已知错误类别规则，也未能定位文件/模块"
    elif location:
        detail = f"{CATEGORY_CN.get(category, category)}：主因候选 {location}（score={top_score:.2f}）"
    else:
        detail = f"{CATEGORY_CN.get(category, category)}：未能定位具体位置"

    return Diagnosis(
        category=category,
        candidates=candidates,
        evidence_chain=evidence.chain(),
        pending_checks=_pending_checks(category, candidates, extracted),
        suggested_actions=_suggested_actions(category, candidates, extracted),
        detail=detail,
        confidence=round(confidence, 2),
    )


def _parse_chain(chain: Iterable[str]) -> list[tuple[str, str]]:
    """把 `[ev-xxx] 描述` 反解析回 (id, 描述)，用于合并证据。"""

    parsed: list[tuple[str, str]] = []
    pattern = re.compile(r"^\[([^\]]+)\]\s*(.*)$")
    for line in chain:
        match = pattern.match(line)
        if match:
            parsed.append((match.group(1), match.group(2)))
    return parsed


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------
def diagnose_text(text: str, *, context: str = "") -> Diagnosis:
    """从 stderr/stdout 文本归因（compile/import/test/missing/timeout/dependency/entry）。"""

    return _diagnose(text or "", context=context)


def _report_dict(report: dict[str, Any] | GateSummary | Any) -> dict[str, Any]:
    if isinstance(report, GateSummary):
        return report.to_dict()
    if isinstance(report, dict):
        return dict(report)
    for method_name in ("to_dict", "model_dump"):
        method = getattr(report, method_name, None)
        if callable(method):
            try:
                data = method()
            except Exception:  # pragma: no cover - 非法对象统一降级
                continue
            if isinstance(data, dict):
                return data
    return {}


def _gate_text(data: dict[str, Any]) -> tuple[str, list[str], list[str], str, str, str, str]:
    """从门禁报告拼装归因文本与提示；返回 (text, hint_files, hint_modules, hint_category, gate_ev, gate_desc, reason)。"""

    kind = str(data.get("kind") or "milestone")
    seq = data.get("milestone_seq")
    reason = str(data.get("reason") or data.get("detail") or "")
    attribution = data.get("attribution")
    if not isinstance(attribution, dict):
        attribution = {}

    hint_category = str(attribution.get("category") or data.get("attribution_category") or "")
    hint_files = [str(item) for item in (attribution.get("files") or []) if item]
    hint_modules = [str(item) for item in (attribution.get("modules") or []) if item]
    # GateSummary 形态：attribution 内联字段被提升到顶层（schemas.GateSummary.attribution_files/modules）
    if not hint_files:
        hint_files = [str(item) for item in (data.get("attribution_files") or []) if item]
    if not hint_modules:
        hint_modules = [str(item) for item in (data.get("attribution_modules") or []) if item]

    gate_evidence = f"ev-gate-{_slug(kind)}" + (f"-{seq}" if seq not in (None, "") else "")
    gate_desc = f"guard 门禁失败：kind={kind} seq={seq if seq not in (None, '') else '-'}；原因：{clip(normalize_space(reason), 240)}"

    parts: list[str] = []
    if reason:
        parts.append(reason)

    for key in ("failed_checks",):
        for item in data.get(key) or []:
            parts.append(str(item))

    for check in data.get("checks") or []:
        if not isinstance(check, dict):
            continue
        check_status = str(check.get("status") or "").lower()
        if check.get("skipped") or check.get("passed") is True or check_status in ("passed", "ok", "success", "skipped"):
            continue
        name = str(check.get("name") or "check")
        detail = str(check.get("detail") or "")
        data_field = check.get("data") if isinstance(check.get("data"), dict) else {}
        stdout = str(data_field.get("stdout") or "")
        stderr = str(data_field.get("stderr") or "")
        timed_out = data_field.get("timed_out")
        command = str(check.get("command") or "")
        block = [
            f"## 检查 {name} 失败",
            f"命令: {command}" if command else "",
            f"returncode: {check.get('returncode')}" if check.get("returncode") is not None else "",
            f"timed_out: {timed_out}" if timed_out else "",
            detail,
            stderr,
            stdout,
        ]
        parts.append("\n".join(part for part in block if part))

    if attribution:
        attribution_detail = str(attribution.get("detail") or "")
        evidence_lines = [str(item) for item in (attribution.get("evidence") or []) if item]
        suggestion = str(attribution.get("suggestion") or "")
        parts.append(attribution_detail)
        parts.extend(evidence_lines)
        if suggestion:
            parts.append(f"guard 建议：{suggestion}")

    text = "\n".join(part for part in parts if part)
    return text, hint_files, hint_modules, hint_category, gate_evidence, gate_desc, reason


def diagnose_gate(report: dict[str, Any] | GateSummary) -> Diagnosis:
    """从 guard 门禁报告归因（优先用报告自带 attribution，再用正则交叉验证）。"""

    data = _report_dict(report)
    if not data:
        return Diagnosis(
            category="unknown",
            candidates=[],
            evidence_chain=[f"[{_ev_cat('unknown')}] 门禁报告格式无法识别（既不是 dict 也没有 to_dict）"],
            pending_checks=["提供 guard 门禁报告（dict/GateSummary）后重试"],
            suggested_actions=["导出 guard 门禁报告 JSON 后重新归因"],
            detail="门禁报告格式无法识别",
            confidence=0.0,
        )

    status = str(data.get("status") or "").lower()
    ok = data.get("ok")
    passed = ok is True or status in ("passed", "ok", "success", "done", "已通过")
    kind = str(data.get("kind") or "milestone")
    seq = data.get("milestone_seq")
    gate_evidence = f"ev-gate-{_slug(kind)}" + (f"-{seq}" if seq not in (None, "") else "")

    if passed:
        return Diagnosis(
            category="unknown",
            candidates=[],
            evidence_chain=[f"[{gate_evidence}] 门禁通过（kind={kind}, status={status or 'passed'}），无失败可归因"],
            pending_checks=[],
            suggested_actions=[],
            detail=f"门禁通过（kind={kind}），无需归因",
            confidence=0.0,
        )

    text, hint_files, hint_modules, hint_category, gate_evidence, gate_desc, reason = _gate_text(data)
    if not (text or "").strip():
        text = f"guard 门禁失败（kind={kind}），报告未提供详细检查输出"
    # attribution.category 缺失/不可识别（如降级门禁的 gate_failure）时，用失败检查项名兜底分类。
    if _GUARD_ALIASES.get(str(hint_category or "").strip(), "") == "":
        failed_names: list[str] = []
        for check in data.get("checks") or []:
            if not isinstance(check, dict):
                continue
            check_status = str(check.get("status") or "").lower()
            if check.get("skipped") or check.get("passed") is True or check_status in ("passed", "ok", "success"):
                continue
            failed_names.append(str(check.get("name") or ""))
        for item in data.get("failed_checks") or []:
            failed_names.append(str(item))
        for name in failed_names:
            mapped = _CHECK_NAME_CATEGORY.get(name)
            if mapped:
                hint_category = mapped
                break
    diag = _diagnose(
        text,
        hint_category=hint_category,
        hint_files=hint_files,
        hint_modules=hint_modules,
        gate_evidence=gate_evidence,
        gate_desc=gate_desc,
    )
    # 报告里若有 guard 自带的分类，则以 guard 为准（本模块只做归一化）。
    mapped = _GUARD_ALIASES.get(str(hint_category or "").strip(), "")
    if mapped and mapped != diag.category:
        diag.category = mapped
        diag.detail = f"{CATEGORY_CN.get(mapped, mapped)}：{clip(normalize_space(reason), 200) or 'guard 门禁归因'}"
    if reason and reason not in diag.detail:
        diag.detail = f"{diag.detail}；门禁原因：{clip(normalize_space(reason), 200)}"
    return diag


# ---------------------------------------------------------------------------
# 确定性修复动作（attempt>0 必须换策略，不原样重复）
# ---------------------------------------------------------------------------
_STRATEGY_PREFIX = "换策略"


def repair_actions(diag: Diagnosis, *, attempt: int = 0) -> list[str]:
    """把 Diagnosis 转成按尝试次数换策略的可执行修复动作。

    attempt=0 用首选策略；attempt=1/2 换用备选策略；attempt>=3 循环策略并加次数标记，
    保证任意 attempt>0 的动作与 attempt=0 不同，且不会原样重复。
    """

    try:
        attempt_value = max(0, int(attempt))
    except (TypeError, ValueError):
        attempt_value = 0

    category = diag.category if diag.category in CATEGORIES else "unknown"
    candidates = list(diag.candidates or [])
    location, line = _primary_location(candidates)
    files = [item for item in _candidate_locations(candidates) if item and not item.startswith("（")]
    path = location if location.endswith((".py", ".pyw", ".json", ".txt", ".md")) else ""
    if not path and files:
        path = files[0]
    module = ""
    module_file = ""
    importer = ""
    for candidate in candidates:
        candidate_location = str(candidate.get("location", ""))
        candidate_reason = str(candidate.get("reason", ""))
        if candidate_location.endswith(".py") and ("import 语句" in candidate_reason or "中的 import" in candidate_reason):
            importer = candidate_location
            break
    for candidate in candidates:
        candidate_location = str(candidate.get("location", ""))
        candidate_reason = str(candidate.get("reason", ""))
        if candidate_location.endswith(".py") and ("模块" in candidate_reason or "导入" in candidate_reason):
            module = candidate_location[:-3].replace("/", ".")
            module_file = candidate_location
            break
    if not module:
        for candidate in candidates:
            candidate_location = str(candidate.get("location", ""))
            if candidate_location.endswith(".py"):
                module = candidate_location[:-3].replace("/", ".")
                module_file = candidate_location
                break
    test = next((item for item in files if "::" in item), "")
    test_file = test.split("::", 1)[0] if test else ""
    package = next((item for item in files if item and "." not in item and "/" not in item and not item.endswith(".py")), "")

    variant = attempt_value % 3
    actions = _strategy_actions(
        category,
        variant=variant,
        path=path,
        line=line,
        module=module,
        module_file=module_file,
        importer=importer,
        test=test,
        test_file=test_file,
        package=package,
        location=location,
    )
    if attempt_value > 0:
        prefix = f"第 {attempt_value + 1} 次修复（{_STRATEGY_PREFIX} {variant + 1}/3）："
        actions = [f"{prefix}{action}" for action in actions]
    return actions


def _candidate_locations(candidates: list[dict[str, Any]]) -> list[str]:
    locations: list[str] = []
    for candidate in candidates:
        location = str(candidate.get("location") or "").strip()
        if location and location not in locations:
            locations.append(location)
    return locations


def _strategy_actions(
    category: str,
    *,
    variant: int,
    path: str,
    line: int | None,
    module: str,
    module_file: str,
    importer: str,
    test: str,
    test_file: str,
    package: str,
    location: str,
) -> list[str]:
    def _clean(value: str) -> str:
        text = str(value or "").strip()
        return "" if not text or text.startswith("（") else text

    target = _clean(path) or _clean(module_file) or _clean(location)
    test = _clean(test)
    test_file = _clean(test_file)
    if category == "compile_error":
        if variant == 0:
            where = f"{target}（第 {line} 行附近）" if line else (target or "报错文件")
            return [f"重写 {where}：修正语法错误，保持原有函数/类签名不变", f"运行 python -m py_compile {target or '目标文件'} 验证语法"]
        if variant == 1:
            return [f"用最小可编译骨架整体重写 {target or '目标文件'}，再逐步补回契约要求的符号", "运行 python -m compileall -q . 全量检查语法，确认没有其他语法错误"]
        return [f"从备份/上一版恢复 {target or '目标文件'} 后重新实现该文件", "重跑失败命令，确认语法错误类别消失"]
    if category == "import_error":
        base = importer or module_file or target
        if variant == 0:
            actions = []
            if module:
                actions.append(f"修复 {base or '报错文件'} 中的导入：模块 {module} 不可导入")
                actions.append(f"创建缺失模块 {_module_path(module)}（若属项目内）；若为第三方依赖则在 requirements.txt 声明")
            else:
                actions.append(f"修复 {base or '报错文件'} 的导入路径/缺失符号")
            actions.append(f"运行 python -c \"import {module}\" 验证导入通过" if module else "运行 python -c \"import 目标模块\" 验证导入通过")
            return actions
        if variant == 1:
            actions = [f"整体重写 {base or '报错文件'} 的 import 段（改为项目内相对导入或标准库等价实现）"]
            if module:
                actions.append(f"用 python -c \"import {module}\" 逐个验证模块，确认缺失位置")
            actions.append("重跑集成 import 门禁")
            return actions
        actions = [f"若 {module or '缺失模块'} 为第三方依赖：在 requirements.txt 声明并安装；否则补齐本地模块 {_module_path(module) if module else '缺失文件'}"]
        actions.append("清理 __pycache__ 后重跑集成 import 门禁")
        return actions
    if category == "test_failure":
        if variant == 0:
            actions = []
            if test:
                actions.append(f"修复实现以通过 {test}（保持接口不变）")
                if test_file:
                    actions.append(f"运行 pytest {test_file} -q 复现并收敛断言差异")
            else:
                actions.append("运行 pytest -x 复现首个失败用例（门禁报告未给出可定位用例）")
            actions.append("禁止修改/跳过测试来让门禁通过")
            return actions
        if variant == 1:
            subject = test_file or target or "被测模块"
            return [f"按失败用例逐条重写被测函数 {subject}（不改测试断言）", "运行 pytest -x 逐条验证，失败用例数必须归零"]
        return [f"隔离最近改动（二分定位首个引入失败的提交/文件：{test_file or target or '项目'}）", "修复后全量重跑 pytest 确认全部通过"]
    if category == "missing_file":
        target = target or (package if package else "")
        if variant == 0:
            return [f"创建缺失文件 {target or '缺失路径'}（按契约骨架 + 必需符号）", "创建后重跑门禁检查文件是否存在"]
        if variant == 1:
            return [f"从计划任务卡重新生成 {target or '缺失文件'}（write_source 任务）", "运行 python -m compileall -q . 与 pytest 验证生成结果"]
        return ["核对契约是否过期：若该文件已不需要，走契约变更流程而不是静默跳过", "重跑门禁确认 missing_file 类别消失"]
    if category == "timeout":
        if variant == 0:
            return [f"缩小执行范围后复跑（单测试/单文件：{target or '目标范围'}）", "排查死循环、阻塞网络调用、大文件 I/O 后重跑门禁"]
        if variant == 1:
            return ["为可疑步骤加计时日志，定位耗时最长的函数/用例", "调大超时预算后仅复跑该步骤，确认是性能问题还是卡死"]
        return [f"用最小样例二分定位超时函数（{target or '入口/测试文件'}）", "修复后重跑完整门禁，确认在预算内完成"]
    if category == "dependency_missing":
        if variant == 0:
            return [f"在 requirements.txt 声明依赖 {package or '缺失包'}", f"安装后重跑门禁：pip install {package or '缺失包'}"]
        if variant == 1:
            return [f"换用标准库等价实现替换 {package or '外部依赖'}，减少安装面", "在干净环境重跑安装门禁，确认无缺失依赖"]
        return [f"固定 {package or '依赖'} 版本并检查索引可用性", "清除 pip 缓存后重装再复跑干净环境门禁"]
    if category == "entry_failure":
        entry = target if target.endswith(".py") else (path or "main.py")
        if variant == 0:
            return [f"修复入口 {entry}：确保 python {entry} --help 返回码 0", "检查入口的语法/import/argparse 后重跑入口门禁"]
        if variant == 1:
            return [f"把入口 {entry} 重写为最小可启动骨架（argparse + 主流程）", f"运行 python {entry} --help 验证返回码为 0"]
        return [f"若入口文件缺失则创建 {entry} 并接入业务模块", "重跑入口冒烟 + 干净环境门禁，确认入口可启动"]
    return [
        f"重跑失败命令并保存完整 stdout/stderr（目标：{_clean(location) or '未知位置'}）",
        "基于完整 traceback 重新归因；若仍为 unknown，提供复现步骤的完整日志",
    ]
