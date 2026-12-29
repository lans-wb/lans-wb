"""反思学习闭环：失败 → 诊断 → 修复 → 沉淀经验（Lesson）→ 自动检查项（probe）→ 复用。

OWNED BY teammate: mcp-server（ctx-pack）。只依赖标准库 + dah.util/paths/schemas。

核心机制（全部确定性，不调用 LLM）：
1. **失败归因**（外部已有）：门禁/诊断给出 error_text / diagnosis / 实际修复动作；
2. `extract_lesson(...)`：只从**真实证据**构造 Lesson——signature 做归一化（去时间/路径/行号/
   内存地址/数字），fix 只来自实际执行过的修复动作，绝不编造；
3. `LessonStore.record(lesson)`：SQLite 落盘，按 signature 去重（重复 → hits+1、last_seen 更新），
   于是「同类失败再出现」时命中计数会增长，复用价值可度量；
4. `LessonStore.recall(task_type, error_classes, role, limit)`：按 同类+2 / 错误类+2 / role+1
   打分，hits 降序稳定排序，取出可复用经验；
5. Lesson 可带确定性 `probe`（{name, glob, pattern, mode: absent|present, message}），
   `probes_from_lessons` + `run_probes(workspace, lessons)` 在下次项目 plan/门禁前自动体检：
   命中即产出 findings（file/line/message），作为证据进入下一步，而不是靠模型「记得」。
6. `stats()` / `govern(min_age_days, max_hits)`：生命周期治理（长期未命中/证据不足的条目
   deprecate），可审计、可回滚。

对外契约（Lead 接线用，签名冻结）：
    extract_lesson(*, error_text="", diagnosis=None, fix_actions=(), files_changed=(),
                   gate_passed=True, project_key="", task_type="build_project") -> Lesson
    LessonStore(path=None).record(lesson) -> str   # 返回 lesson id；无效/空签名返回 ""
    LessonStore.recall(task_type="", error_classes=(), role="", limit=5) -> list[Lesson]
    LessonStore.stats() -> dict
    LessonStore.govern(*, min_age_days=30, max_hits=0) -> dict
    LessonStore.close() -> None
    probes_from_lessons(lessons) -> list[dict]
    run_probes(workspace, lessons=None) -> {"checked": int, "findings": [...], "hits": int}

边界：只沉淀结构化证据；不做在线训练/权重更新；probe 只做 pathlib+re 的确定性检查，不执行代码。
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import paths, util

__all__ = [
    "Lesson",
    "LessonStore",
    "extract_lesson",
    "infer_error_class",
    "infer_role",
    "probes_from_lessons",
    "run_probes",
    "signature",
]

#: 默认经验库路径（data/lessons.db；测试/调用方可完全覆盖）
DEFAULT_DB = paths.DATA_DIR / "lessons.db"

#: 单条经验文本字段上限（防止异常输入把 DB/上下文撑爆）
_FIELD_CLIP = 600
#: 单次 run_probes 最多产出的 findings 条数
MAX_FINDINGS = 200
#: probe 扫描单文件上限（超过跳过，避免大文件拖慢）
MAX_FILE_BYTES = 2 * 1024 * 1024

#: 与 dah.diagnose.CATEGORY_CN 对齐的错误类（无法归因时用 unknown）
ERROR_CLASSES = (
    "compile_error",
    "import_error",
    "test_failure",
    "missing_file",
    "timeout",
    "dependency_missing",
    "entry_failure",
    "contract_mismatch",
    "permission",
    "unknown",
)

#: 错误类推断规则（顺序敏感：先具体后泛化）
_ERROR_CLASS_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("import_error", ("modulenotfounderror", "importerror", "cannot import", "no module named", "导入失败")),
    ("dependency_missing", ("cannot find package", "找不到依赖", "依赖缺失", "is not installed")),
    ("missing_file", ("filenotfounderror", "no such file", "file not found", "文件缺失", "缺少文件", "不存在")),
    ("compile_error", ("syntaxerror", "indentationerror", "compileall", "编译错误", "语法错误")),
    ("test_failure", ("assertionerror", "pytest", "test failed", "测试失败", "断言失败")),
    ("timeout", ("timeout", "timed out", "超时")),
    ("entry_failure", ("入口", "entry", "main.py", "__main__", "run.bat", "无法启动")),
    ("contract_mismatch", ("contract", "契约", "required symbol", "缺少符号", "未声明", "文件清单")),
    ("permission", ("permissiondenied", "access denied", "权限", "拒绝访问")),
)

#: 角色推断规则（文件路径 → 角色；顺序敏感）
_ROLE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tests", ("test_", "/tests/", "tests/", "conftest.py")),
    ("store", ("store", "storage", "persist", "db.py", "repository")),
    ("service", ("service", "logic", "core", "domain")),
    ("api", ("api", "route", "handler", "endpoint", "view")),
    ("web", (".html", ".css", ".js", "template", "static")),
    ("entry", ("__main__", "main.py", "app.py", "cli.py", "run.bat", "entry")),
    ("model", ("model", "schema", "entity")),
)

# 签名归一化：时间/ID/地址/路径/行号/文件名/数字全部抽象掉（同错不同环境 → 同 signature）
_RE_TIMESTAMP = re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_RE_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_RE_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_RE_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
_RE_WIN_PATH = re.compile(r"[A-Za-z]:[\\/][^\s'\"<>|，。；;：:]*")
_RE_UNC_PATH = re.compile(r"\\\\[^\s'\"<>|，。；;：:]+")
_RE_POSIX_PATH = re.compile(r"(?<![\w.\-])/(?:[^\s'\"<>|，。；;：:]+)")
_RE_LINE = re.compile(r"(?i)\b(?:line|第)\s*\d+\b")
_RE_FILE = re.compile(
    r"[\w\-.]+\.(?:py|pyi|json|jsonl|md|txt|toml|ya?ml|csv|ini|cfg|bat|sh|ps1|js|ts|html|css|sqlite|db|log)\b",
    re.IGNORECASE,
)
_RE_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
_RE_NO_MODULE = re.compile(r"no module named ['\"]([\w.\-]+)['\"]", re.IGNORECASE)
_RE_QUOTED_FILE = re.compile(
    r"['\"]([^'\"\n]{1,120}\.(?:py|pyi|json|jsonl|md|txt|toml|ya?ml|csv|ini|cfg|bat|sh|ps1))['\"]",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Lesson 数据模型
# ---------------------------------------------------------------------------
@dataclass
class Lesson:
    """一条可复用的「失败→修复」经验（确定性结构，JSON 友好）。"""

    id: str = ""
    task_type: str = "build_project"
    error_class: str = "unknown"
    signature: str = ""
    root_cause: str = ""
    fix: str = ""
    fix_actions: list[str] = field(default_factory=list)
    applicability: dict[str, Any] = field(default_factory=dict)
    probe: dict[str, Any] = field(default_factory=dict)
    project_key: str = ""
    hits: int = 1
    status: str = "active"
    created_ts: str = ""
    last_seen_ts: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为 dict（键稳定，供 CLI/MCP/审计使用）。"""
        return {
            "id": str(self.id),
            "task_type": str(self.task_type),
            "error_class": str(self.error_class),
            "signature": str(self.signature),
            "root_cause": str(self.root_cause),
            "fix": str(self.fix),
            "fix_actions": [str(item) for item in (self.fix_actions or [])],
            "applicability": _json_copy(self.applicability),
            "probe": _json_copy(self.probe),
            "project_key": str(self.project_key),
            "hits": int(self.hits),
            "status": str(self.status),
            "created_ts": str(self.created_ts),
            "last_seen_ts": str(self.last_seen_ts),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Lesson":
        """宽松反序列化：缺字段用默认值，坏类型就地降级（不抛异常）。"""
        if not isinstance(data, Mapping):
            return cls()
        return cls(
            id=_text(data.get("id")),
            task_type=_text(data.get("task_type")) or "build_project",
            error_class=_text(data.get("error_class")) or "unknown",
            signature=_text(data.get("signature")),
            root_cause=_text(data.get("root_cause")),
            fix=_text(data.get("fix")),
            fix_actions=_text_list(data.get("fix_actions")),
            applicability=_json_dict(data.get("applicability")),
            probe=_json_dict(data.get("probe")),
            project_key=_text(data.get("project_key")),
            hits=_int_or(data.get("hits"), 1),
            status=_text(data.get("status")) or "active",
            created_ts=_text(data.get("created_ts")),
            last_seen_ts=_text(data.get("last_seen_ts")),
        )

    def to_json(self, *, indent: int | None = None) -> str:
        """JSON 文本（ensure_ascii=False）。"""
        return util.json_dumps(self.to_dict(), indent=indent)


# ---------------------------------------------------------------------------
# 通用小工具（全部容错，坏数据不抛）
# ---------------------------------------------------------------------------
def _text(value: Any) -> str:
    if value is None:
        return ""
    return util.clip(util.normalize_space(str(value)), _FIELD_CLIP)


def _text_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return [util.clip(value, _FIELD_CLIP)] if value.strip() else []
        return _text_list(parsed)
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            text = _text(item)
            if text and text not in result:
                result.append(text)
        return result
    text = _text(value)
    return [text] if text else []


def _json_dict(value: Any, *, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return dict(default or {})
        return dict(parsed) if isinstance(parsed, Mapping) else dict(default or {})
    return dict(default or {})


def _json_copy(value: Any) -> Any:
    """深拷贝 JSON 兼容结构（失败退化为 str，保证可序列化）。"""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):  # pragma: no cover - 防御
        return str(value)


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _age_days(ts: str, *, now: float | None = None) -> float | None:
    """解析 ISO 时间并返回距今天数；解析失败返回 None（坏数据不抛）。"""
    text = str(ts or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d"):
        try:
            moment = datetime.strptime(text[: len(datetime.now().strftime(fmt))], fmt)
        except ValueError:
            continue
        current = time.time() if now is None else now
        return max(0.0, (current - moment.timestamp()) / 86400.0)
    return None


# ---------------------------------------------------------------------------
# 签名归一化 & 归因推断
# ---------------------------------------------------------------------------
def signature(error_text: str, *, limit: int = 300) -> str:
    """把错误文本归一成稳定签名：去时间/路径/行号/文件名/数字/内存地址。

    目标：同一个错误在不同项目/不同路径/不同计时下得到同一个 signature，
    从而让 LessonStore 的去重与 hits 计数有意义。
    """
    text = util.normalize_space(str(error_text or ""))
    if not text:
        return ""
    text = _RE_TIMESTAMP.sub("<time>", text)
    text = _RE_CLOCK.sub("<time>", text)
    text = _RE_UUID.sub("<id>", text)
    text = _RE_HEX.sub("<addr>", text)
    text = _RE_WIN_PATH.sub("<path>", text)
    text = _RE_UNC_PATH.sub("<path>", text)
    text = _RE_POSIX_PATH.sub("<path>", text)
    text = _RE_LINE.sub("line <n>", text)
    text = _RE_FILE.sub("<file>", text)
    text = _RE_NUMBER.sub("<n>", text)
    text = text.lower()
    text = re.sub(r"(?:<path>\s*){2,}", "<path>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return util.clip(text, int(limit))


def infer_error_class(error_text: str, *, category: str = "") -> str:
    """错误分类：优先用真实 diagnosis.category，其次按关键词规则推断。"""
    name = util.normalize_space(str(category or "")).lower()
    if name and name != "unknown":
        return name
    lowered = str(error_text or "").lower()
    for error_class, keywords in _ERROR_CLASS_RULES:
        if any(keyword in lowered for keyword in keywords):
            return error_class
    return "unknown"


def infer_role(files_changed: Iterable[Any]) -> str:
    """从改动文件推断角色（tests/store/service/api/web/entry/model）；无匹配返回 ""。"""
    normalized = [str(item).replace("\\", "/").lower() for item in (files_changed or []) if str(item).strip()]
    for role, keywords in _ROLE_RULES:
        for path in normalized:
            if any(keyword in path for keyword in keywords):
                return role
    return ""


def _diagnosis_dict(diagnosis: Any) -> dict[str, Any]:
    """把 Diagnosis 对象/dict/None 统一成 dict（坏对象返回 {}）。"""
    if diagnosis is None:
        return {}
    if isinstance(diagnosis, Mapping):
        return {str(key): value for key, value in diagnosis.items()}
    to_dict = getattr(diagnosis, "to_dict", None)
    if callable(to_dict):
        try:
            data = to_dict()
        except Exception:  # noqa: BLE001 - 坏对象不影响经验提取
            return {}
        return {str(key): value for key, value in data.items()} if isinstance(data, Mapping) else {}
    if hasattr(diagnosis, "__dict__"):
        return {str(key): value for key, value in vars(diagnosis).items()}
    return {}


def _root_cause(diag: Mapping[str, Any], error_text: str) -> str:
    """根因摘要：只取真实诊断/错误文本，不猜测。"""
    detail = _text(diag.get("detail"))
    if detail:
        return detail
    category = _text(diag.get("category"))
    candidates = diag.get("candidates") or []
    if isinstance(candidates, (list, tuple)):
        for candidate in candidates[:2]:
            if isinstance(candidate, Mapping):
                location = _text(candidate.get("location") or candidate.get("file"))
                if location:
                    return f"{category or 'unknown'}: {location}"[: _FIELD_CLIP]
    first_line = next((line.strip() for line in str(error_text or "").splitlines() if line.strip()), "")
    if first_line:
        return util.clip(first_line, _FIELD_CLIP)
    return f"{category or 'unknown'}（诊断未给出 detail）" if category else ""


def _fix_summary(actions: Sequence[str], files: Sequence[str], *, gate_passed: bool) -> str:
    """修复摘要：只描述实际执行过的动作（禁止编造）。"""
    if not actions:
        return ""
    parts = [f"实际执行 {len(actions)} 个修复动作：" + "；".join(actions[:4])]
    if files:
        parts.append("涉及文件：" + ", ".join(files[:5]))
    parts.append("修复后门禁通过" if gate_passed else "修复后门禁未通过（记录为待验证经验）")
    return util.clip("；".join(parts), _FIELD_CLIP)


def _expected_file(error_text: str, files_changed: Sequence[str]) -> str:
    """从改动文件或错误文本里找「上次缺失/应存在」的文件名（只用于 probe 提示）。"""
    for path in files_changed:
        name = Path(str(path).replace("\\", "/")).name
        if name:
            return name
    match = _RE_QUOTED_FILE.search(str(error_text or ""))
    if match:
        return Path(match.group(1).replace("\\", "/")).name
    return ""


#: 常见源码根目录名（`<src>/pkg/...` 布局时，项目包根是下一段）
_SOURCE_DIR_NAMES = frozenset({"src", "lib", "source", "sources", "app", "apps", "packages"})
#: 从证据文本里提取相对 .py 路径（如 synth12/mod_01/service.py）
_RE_PROJECT_PATH = re.compile(r"(?<![\w/\\.:-])((?:[A-Za-z_][\w.\-]*/)+[A-Za-z_][\w.\-]*\.py)")


def _normalize_project_path(raw: Any) -> str:
    """把候选位置归一成相对项目路径（去盘符/行号/反斜杠/./ 前缀）。"""
    text = _text(raw).split(":", 1)[0].strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _collect_project_paths(
    files_changed: Sequence[str], diag: Mapping[str, Any], error_text: str
) -> list[str]:
    """收集项目内相对路径证据：files_changed + 诊断 candidates + 证据链/错误文本里的 .py 路径。

    只保留相对路径（绝对路径无法可靠判断项目包根）；去重保序、确定性。
    """
    collected: list[str] = []
    for item in files_changed or ():
        path = _normalize_project_path(item)
        if path:
            collected.append(path)
    candidates = diag.get("candidates") or []
    if isinstance(candidates, (list, tuple)):
        for candidate in candidates[:10]:
            if isinstance(candidate, Mapping):
                path = _normalize_project_path(candidate.get("location") or candidate.get("file"))
                if path:
                    collected.append(path)
    blobs = [str(error_text or ""), _text(diag.get("detail"))]
    chain = diag.get("evidence_chain") or []
    if isinstance(chain, (list, tuple)):
        blobs.extend(str(item) for item in chain[:20])
    for blob in blobs:
        for match in _RE_PROJECT_PATH.finditer(blob):
            path = _normalize_project_path(match.group(1))
            if path:
                collected.append(path)
    result: list[str] = []
    for path in collected:
        if not path or re.match(r"^[A-Za-z]:/", path) or path.startswith("/"):
            continue
        if path not in result:
            result.append(path)
    return result


def _project_package_roots(paths: Sequence[str]) -> set[str]:
    """从相对路径推断项目自身顶层包名：`synth12/mod_01/a.py` → {"synth12"}。"""
    roots: set[str] = set()
    for path in paths:
        segments = [seg for seg in path.split("/") if seg and seg not in (".", "..")]
        if len(segments) < 2:
            continue
        first = segments[0]
        if not first.isidentifier():
            continue
        if first.lower() in _SOURCE_DIR_NAMES and len(segments) >= 3 and segments[1].isidentifier():
            first = segments[1]
        if first.isidentifier():
            roots.add(first)
    return roots


def _missing_module(error_text: str) -> str:
    """取 `No module named 'X.Y.Z'` 里的完整模块名；没有返回 ""。"""
    match = _RE_NO_MODULE.search(str(error_text or ""))
    return match.group(1) if match else ""


def _is_self_package(module: str, roots: set[str]) -> bool:
    """判断缺失模块是否属于项目自身包（项目包根 == 模块首段/前两段）。"""
    parts = [part for part in str(module or "").split(".") if part]
    if not parts or not roots:
        return False
    if parts[0] in roots:
        return True
    return len(parts) >= 2 and ".".join(parts[:2]) in roots


def _nested_import_pattern(sub: str) -> str:
    """生成「包内重复嵌套相对导入」的最小匹配模式。

    - 子包名带数字后缀（如 mod_01）→ `from .mod_[0-9]+`（覆盖同族 mod_02/mod_12，且不会误伤
      `.models` 这种正常相对导入）；
    - 否则 → `from .<sub>` 精确匹配。
    """
    numbered = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*?)(\d+)", sub)
    if numbered and numbered.group(1):
        return rf"(?m)^\s*from\s+\.{re.escape(numbered.group(1))}[0-9]+\b"
    return rf"(?m)^\s*from\s+\.{re.escape(sub)}\b"


def _nested_relative_probe(
    module: str,
    paths: Sequence[str],
    roots: set[str],
) -> dict[str, Any]:
    """嵌套包相对导入的精确 probe（只匹配会解析到错误模块的最小模式）。

    适用形状：`No module named 'pkg.sub.sub'`（包名重复）+ 有证据显示文件位于 `pkg/sub/`。
    生成 `from .sub` 类相对导入的 absent 检查——不生成「禁止所有相对导入」的过宽规则。
    证据不足时返回 {}（宁可没有 probe，也不产生可能误报的检查）。
    """
    parts = [part for part in str(module or "").split(".") if part]
    if len(parts) < 3:
        return {}
    root, sub, leaf = parts[0], parts[1], parts[2]
    if root not in roots or not sub.isidentifier():
        return {}
    if leaf != sub:
        # 只有「包名重复」才能从错误名精确重建最小模式；其它形状保守放弃。
        return {}
    prefix = f"{root}/{sub}/"
    if not any(path.startswith(prefix) for path in paths):
        return {}
    pattern = _nested_import_pattern(sub)
    return {
        "name": f"nested_relative_import_{sub}",
        "glob": "**/*.py",
        "pattern": pattern,
        "mode": "absent",
        "message": (
            f"上次失败：嵌套包内用 `from .{sub}` 会解析到错误路径 {root}.{sub}.{sub}；"
            f"改用绝对导入 `from {root}.{sub}.xxx import ...` 或包内相对导入 `from .xxx import ...`"
        ),
    }


def _derive_probe(
    error_class: str,
    error_text: str,
    files_changed: Sequence[str],
    diag: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """从错误证据推导一个确定性 probe（只覆盖高置信、可执行的检查；否则返回 {}）。

    支持的推导（注意误报防护）：
    - `No module named 'X'`：
        · X 属于项目自身包（由 files_changed/诊断路径推断包根）→ **绝不**生成
          forbid_import_X；若同时是「包名重复」的嵌套相对导入错误，生成精确的
          `from .<sub>` 相对导入检查（见 `_nested_relative_probe`）；
        · X 是第三方模块 → 禁止再 import X（mode=absent，扫 **/*.py）；
    - missing_file → 要求上次缺失的文件存在（mode=present，pattern=None 表示只查存在性）；
    - test_failure → 要求 tests 下存在 pytest 测试函数（mode=present）。
    """
    diag_map = diag if isinstance(diag, Mapping) else {}
    lowered = str(error_text or "").lower()
    module = _missing_module(error_text)
    if module:
        paths = _collect_project_paths(files_changed, diag_map, error_text)
        roots = _project_package_roots(paths)
        if _is_self_package(module, roots):
            # 自身包：禁止 import 自己 100% 误报 → 只有能精确重建时给 probe，否则 None
            return _nested_relative_probe(module, paths, roots)
        parts = [part for part in module.split(".") if part]
        if len(parts) >= 3 and parts[1] == parts[2]:
            # 包名重复但无法确认是自身包：宁可没有 probe，也不猜（避免误报）
            return {}
        module_root = parts[0] if parts else module
        if module_root and module_root not in sys.stdlib_module_names:
            return {
                "name": f"forbid_import_{module_root}",
                "glob": "**/*.py",
                "pattern": rf"(?m)^\s*(?:import|from)\s+{re.escape(module_root)}\b",
                "mode": "absent",
                "message": f"上次失败：缺少第三方模块 {module_root}；下次交付前检查不应再依赖它",
            }
    if error_class == "missing_file":
        expected = _expected_file(error_text, files_changed)
        if expected:
            return {
                "name": f"file_exists_{expected}",
                "glob": f"**/{expected}",
                "pattern": None,
                "mode": "present",
                "message": f"上次失败：缺少文件 {expected}；重生成后该文件应存在",
            }
    if error_class == "test_failure":
        return {
            "name": "tests_present",
            "glob": "tests/**/*.py",
            "pattern": r"(?m)^\s*def\s+test_",
            "mode": "present",
            "message": "上次失败：测试未通过；下次交付前 tests/ 下必须有 pytest 测试函数",
        }
    if "readme" in lowered and error_class in ("missing_file", "contract_mismatch"):
        return {
            "name": "readme_present",
            "glob": "README*",
            "pattern": None,
            "mode": "present",
            "message": "上次失败：缺少 README；交付前应存在 README 文件",
        }
    return {}


def _normalize_probe(probe: Any) -> dict[str, Any]:
    """校验/归一 probe 结构；非法返回 {}（坏数据不抛）。"""
    if not isinstance(probe, Mapping):
        return {}
    name = _text(probe.get("name"))
    glob = _text(probe.get("glob"))
    mode = _text(probe.get("mode")).lower()
    pattern = probe.get("pattern")
    if not glob or mode not in ("absent", "present"):
        return {}
    if pattern is not None:
        pattern = str(pattern)
        try:
            re.compile(pattern)
        except re.error:
            return {}
    return {
        "name": name or "probe",
        "glob": glob,
        "pattern": pattern,
        "mode": mode,
        "message": _text(probe.get("message")),
    }


# ---------------------------------------------------------------------------
# extract_lesson（Lead 冻结签名）
# ---------------------------------------------------------------------------
def _lesson_id(task_type: str, error_class: str, sig: str) -> str:
    return f"les_{util.stable_hash(task_type, error_class, sig, length=12)}"


def extract_lesson(
    *,
    error_text: str = "",
    diagnosis: Any = None,
    fix_actions: Sequence[str] = (),
    files_changed: Sequence[str] = (),
    gate_passed: bool = True,
    project_key: str = "",
    task_type: str = "build_project",
) -> Lesson:
    """从真实证据构造 Lesson（异常安全：任何坏参数都不抛，返回可用 Lesson）。

    - signature：error_text + diagnosis.detail/evidence_chain 归一化后得到；
    - error_class：优先 diagnosis.category，其次关键词推断；
    - root_cause：diagnosis.detail > candidates 位置 > error_text 首行；
    - fix：只来自 fix_actions（+ files_changed），无动作时为空串（不编造）；
    - applicability：role（从 files_changed 推断）、files_changed、gate_passed 等；
    - probe：从错误证据推导确定性检查项（可选）。
    """
    try:
        return _extract_lesson_impl(
            error_text=error_text,
            diagnosis=diagnosis,
            fix_actions=fix_actions,
            files_changed=files_changed,
            gate_passed=gate_passed,
            project_key=project_key,
            task_type=task_type,
        )
    except Exception as exc:  # noqa: BLE001 - 契约要求坏参数不炸
        return Lesson(
            task_type=_text(task_type) or "build_project",
            error_class="unknown",
            signature="",
            root_cause=f"经验提取失败（参数异常，已忽略）：{type(exc).__name__}: {exc}"[: _FIELD_CLIP],
            applicability={"insufficient_evidence": True, "extract_error": f"{type(exc).__name__}: {exc}"},
            project_key=_text(project_key),
            hits=1,
            status="active",
        )


def _extract_lesson_impl(
    *,
    error_text: str,
    diagnosis: Any,
    fix_actions: Sequence[str],
    files_changed: Sequence[str],
    gate_passed: bool,
    project_key: str,
    task_type: str,
) -> Lesson:
    diag = _diagnosis_dict(diagnosis)
    actions = _text_list(fix_actions)
    files = [str(item).replace("\\", "/").strip() for item in files_changed if str(item).strip()]
    files = list(dict.fromkeys(item for item in files if item))
    error_parts: list[str] = []
    text_value = str(error_text or "").strip()
    if text_value:
        error_parts.append(text_value)
    detail = _text(diag.get("detail"))
    if detail:
        error_parts.append(detail)
    evidence_chain = diag.get("evidence_chain") or []
    if isinstance(evidence_chain, (list, tuple)):
        error_parts.extend(_text(item) for item in evidence_chain[:5] if _text(item))
    raw_error = "\n".join(error_parts).strip()
    sig = signature(raw_error)
    if not sig:
        # 没有真实错误证据：不沉淀伪经验（返回可识别但 signature 为空的 Lesson）
        return Lesson(
            task_type=_text(task_type) or "build_project",
            error_class="unknown",
            signature="",
            root_cause="证据不足：未提供 error_text/diagnosis，不生成经验",
            applicability={"insufficient_evidence": True},
            project_key=_text(project_key),
            hits=1,
            status="active",
        )
    error_class = infer_error_class(raw_error, category=_text(diag.get("category")))
    root_cause = _root_cause(diag, raw_error)
    fix = _fix_summary(actions, files, gate_passed=bool(gate_passed))
    role = infer_role(files)
    now = util.now_iso()
    return Lesson(
        id=_lesson_id(_text(task_type) or "build_project", error_class, sig),
        task_type=_text(task_type) or "build_project",
        error_class=error_class,
        signature=sig,
        root_cause=root_cause,
        fix=fix,
        fix_actions=actions,
        applicability={
            "role": role,
            "files_changed": files[:20],
            "gate_passed": bool(gate_passed),
            "error_class": error_class,
            "has_fix_actions": bool(actions),
        },
        probe=_derive_probe(error_class, raw_error, files, diag),
        project_key=_text(project_key),
        hits=1,
        status="active",
        created_ts=now,
        last_seen_ts=now,
    )


# ---------------------------------------------------------------------------
# LessonStore
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    id TEXT PRIMARY KEY,
    task_type TEXT NOT NULL DEFAULT '',
    error_class TEXT NOT NULL DEFAULT '',
    signature TEXT NOT NULL DEFAULT '',
    root_cause TEXT NOT NULL DEFAULT '',
    fix TEXT NOT NULL DEFAULT '',
    fix_actions TEXT NOT NULL DEFAULT '[]',
    applicability TEXT NOT NULL DEFAULT '{}',
    probe TEXT NOT NULL DEFAULT '{}',
    project_key TEXT NOT NULL DEFAULT '',
    created_ts TEXT NOT NULL DEFAULT '',
    last_seen_ts TEXT NOT NULL DEFAULT '',
    hits INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_lessons_signature ON lessons(signature);
CREATE INDEX IF NOT EXISTS idx_lessons_task_type ON lessons(task_type);
CREATE INDEX IF NOT EXISTS idx_lessons_status ON lessons(status);
"""

_COLUMNS = (
    "id",
    "task_type",
    "error_class",
    "signature",
    "root_cause",
    "fix",
    "fix_actions",
    "applicability",
    "probe",
    "project_key",
    "created_ts",
    "last_seen_ts",
    "hits",
    "status",
)


def _row_to_lesson(row: sqlite3.Row) -> Lesson | None:
    """DB 行 → Lesson；坏行返回 None（加载容错，不抛）。"""
    try:
        lesson = Lesson(
            id=str(row["id"] or ""),
            task_type=str(row["task_type"] or ""),
            error_class=str(row["error_class"] or "unknown"),
            signature=str(row["signature"] or ""),
            root_cause=str(row["root_cause"] or ""),
            fix=str(row["fix"] or ""),
            fix_actions=_text_list(row["fix_actions"]),
            applicability=_json_dict(row["applicability"]),
            probe=_json_dict(row["probe"]),
            project_key=str(row["project_key"] or ""),
            created_ts=str(row["created_ts"] or ""),
            last_seen_ts=str(row["last_seen_ts"] or ""),
            hits=_int_or(row["hits"], 1),
            status=str(row["status"] or "active"),
        )
    except (sqlite3.Error, KeyError, IndexError, TypeError, ValueError):
        return None
    if not lesson.id or not lesson.signature:
        return None
    return lesson


class LessonStore:
    """SQLite 经验库（默认 data/lessons.db；线程内使用即可，WAL + 原子写）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        raw = path if path is not None else DEFAULT_DB
        if str(raw) == ":memory:":
            self.db_path = ":memory:"
            self._conn: sqlite3.Connection | None = sqlite3.connect(":memory:")
        else:
            target = Path(raw).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(target)
            self._conn = sqlite3.connect(self.db_path)
        assert self._conn is not None
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("LessonStore 已关闭")
        return self._conn

    @property
    def closed(self) -> bool:
        return self._conn is None

    def close(self) -> None:
        """关闭连接（幂等，可重复调用）。"""
        if self._conn is not None:
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "LessonStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __len__(self) -> int:
        return int(self._require_conn().execute("SELECT COUNT(*) FROM lessons").fetchone()[0])

    # ------------------------------------------------------------------
    # 写入（按 signature 去重）
    # ------------------------------------------------------------------
    def record(self, lesson: Any) -> str:
        """记录一条经验；同 signature 重复出现 → hits+1 / last_seen 更新。

        返回存储的 lesson id；坏参数/空签名返回 ""（不抛异常）。
        """
        try:
            if not isinstance(lesson, Lesson):
                lesson = Lesson.from_dict(lesson)
            sig = util.normalize_space(str(lesson.signature or ""))
            if not sig:
                return ""
            conn = self._require_conn()
            now = util.now_iso()
            with conn:
                row = conn.execute(
                    "SELECT id, probe FROM lessons WHERE signature = ?", (sig,)
                ).fetchone()
                if row is not None:
                    existing_id = str(row["id"] or "")
                    conn.execute(
                        "UPDATE lessons SET hits = hits + 1, last_seen_ts = ?, status = 'active' WHERE id = ?",
                        (now, existing_id),
                    )
                    # 已有条目缺 probe 时补上（不覆盖已有 probe）
                    if not _json_dict(row["probe"]) and lesson.probe:
                        conn.execute(
                            "UPDATE lessons SET probe = ? WHERE id = ?",
                            (util.json_dumps(_json_copy(lesson.probe)), existing_id),
                        )
                    return existing_id
                lesson_id = str(lesson.id or "") or _lesson_id(
                    str(lesson.task_type or "build_project"), str(lesson.error_class or "unknown"), sig
                )
                conn.execute(
                    f"INSERT OR REPLACE INTO lessons ({', '.join(_COLUMNS)}) VALUES "
                    f"({', '.join('?' for _ in _COLUMNS)})",
                    (
                        lesson_id,
                        str(lesson.task_type or "build_project"),
                        str(lesson.error_class or "unknown"),
                        sig,
                        str(lesson.root_cause or ""),
                        str(lesson.fix or ""),
                        util.json_dumps(_text_list(lesson.fix_actions)),
                        util.json_dumps(_json_dict(lesson.applicability)),
                        util.json_dumps(_json_dict(lesson.probe)),
                        str(lesson.project_key or ""),
                        str(lesson.created_ts or now),
                        str(lesson.last_seen_ts or now),
                        max(1, _int_or(lesson.hits, 1)),
                        str(lesson.status or "active"),
                    ),
                )
            return lesson_id
        except (sqlite3.Error, RuntimeError, TypeError, ValueError):  # 坏参数/关库 → ""，不炸
            return ""

    # ------------------------------------------------------------------
    # 读取 / 复用
    # ------------------------------------------------------------------
    def lessons(self, *, status: str = "", limit: int = 50) -> list[Lesson]:
        """按写入顺序列出经验（可选状态过滤）；坏行跳过。"""
        conn = self._require_conn()
        sql = "SELECT * FROM lessons"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(str(status))
        sql += " ORDER BY rowid ASC LIMIT ?"
        params.append(_clamp(limit, 1, 500))
        return [lesson for row in conn.execute(sql, params) if (lesson := _row_to_lesson(row)) is not None]

    def get(self, lesson_id: str) -> Lesson | None:
        """按 id 取一条（不存在/坏行返回 None）。"""
        row = self._require_conn().execute("SELECT * FROM lessons WHERE id = ?", (str(lesson_id),)).fetchone()
        return _row_to_lesson(row) if row is not None else None

    def by_signature(self, sig: str) -> Lesson | None:
        """按归一化签名取一条（去重查询用）。"""
        row = self._require_conn().execute("SELECT * FROM lessons WHERE signature = ?", (str(sig),)).fetchone()
        return _row_to_lesson(row) if row is not None else None

    def recall(
        self,
        task_type: str = "",
        error_classes: Iterable[str] = (),
        role: str = "",
        limit: int = 5,
    ) -> list[Lesson]:
        """召回可复用经验（打分：同类+2 / 错误类+2 / role+1；hits 降序稳定排序）。

        - 给了任一过滤条件时只返回 score>0 的条目（避免把无关经验塞给调用方）；
        - 不给过滤条件时按 hits 降序返回 top N（人工审阅/统计用）。
        """
        conn = self._require_conn()
        limit_value = _clamp(limit, 1, 50)
        wanted_classes = {str(item).strip() for item in (error_classes or ()) if str(item).strip()}
        wanted_task = str(task_type or "").strip()
        wanted_role = str(role or "").strip()
        has_filter = bool(wanted_task or wanted_classes or wanted_role)
        scored: list[tuple[int, int, str, Lesson]] = []
        for row in conn.execute("SELECT * FROM lessons WHERE status = 'active' ORDER BY rowid ASC"):
            lesson = _row_to_lesson(row)
            if lesson is None:
                continue
            score = 0
            if wanted_task and lesson.task_type == wanted_task:
                score += 2
            if wanted_classes and lesson.error_class in wanted_classes:
                score += 2
            if wanted_role and str(lesson.applicability.get("role") or "") == wanted_role:
                score += 1
            if has_filter and score == 0:
                continue
            scored.append((-score, -int(lesson.hits), str(lesson.id), lesson))
        scored.sort(key=lambda item: item[:3])
        return [item[3] for item in scored[:limit_value]]

    # ------------------------------------------------------------------
    # 统计 / 治理
    # ------------------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        """库统计（确定性排序：task_type/error_class 按名称升序）。"""
        conn = self._require_conn()
        total = int(conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0])
        active = int(conn.execute("SELECT COUNT(*) FROM lessons WHERE status = 'active'").fetchone()[0])
        hits_total = int(conn.execute("SELECT COALESCE(SUM(hits), 0) FROM lessons").fetchone()[0])
        task_types = {
            str(row["task_type"]): int(row["n"])
            for row in conn.execute(
                "SELECT task_type, COUNT(*) AS n FROM lessons GROUP BY task_type ORDER BY task_type"
            )
        }
        error_classes = {
            str(row["error_class"]): int(row["n"])
            for row in conn.execute(
                "SELECT error_class, COUNT(*) AS n FROM lessons GROUP BY error_class ORDER BY error_class"
            )
        }
        top = [
            {"id": str(row["id"]), "task_type": str(row["task_type"]), "error_class": str(row["error_class"]),
             "hits": int(row["hits"]), "fix": str(row["fix"])[:160]}
            for row in conn.execute(
                "SELECT * FROM lessons WHERE status = 'active' ORDER BY hits DESC, id ASC LIMIT 5"
            )
        ]
        return {
            "db": self.db_path,
            "total": total,
            "active": active,
            "deprecated": total - active,
            "hits_total": hits_total,
            "task_types": task_types,
            "error_classes": error_classes,
            "top": top,
        }

    def govern(self, *, min_age_days: int = 30, max_hits: int = 0) -> dict[str, Any]:
        """生命周期治理：长期未命中且命中次数低的经验标记 deprecated。

        规则：status='active' 且 age(last_seen_ts) >= min_age_days 且 hits <= max_hits
        → status='deprecated'。返回候选/已废弃/保留统计（确定性、可审计）。
        """
        conn = self._require_conn()
        age_limit = max(0, _int_or(min_age_days, 30))
        hit_limit = max(0, _int_or(max_hits, 0))
        candidates: list[dict[str, Any]] = []
        for row in conn.execute("SELECT * FROM lessons WHERE status = 'active' ORDER BY rowid ASC"):
            lesson = _row_to_lesson(row)
            if lesson is None:
                continue
            age = _age_days(lesson.last_seen_ts)
            if age is None or age < age_limit or int(lesson.hits) > hit_limit:
                continue
            candidates.append(
                {
                    "id": lesson.id,
                    "task_type": lesson.task_type,
                    "error_class": lesson.error_class,
                    "hits": int(lesson.hits),
                    "age_days": round(age, 1),
                }
            )
        deprecated = [item["id"] for item in candidates]
        if deprecated:
            with conn:
                conn.executemany(
                    "UPDATE lessons SET status = 'deprecated' WHERE id = ?",
                    [(lesson_id,) for lesson_id in deprecated],
                )
        active = int(conn.execute("SELECT COUNT(*) FROM lessons WHERE status = 'active'").fetchone()[0])
        return {
            "db": self.db_path,
            "deprecated": deprecated,
            "count": len(deprecated),
            "kept_active": active,
            "candidates": candidates,
            "min_age_days": age_limit,
            "max_hits": hit_limit,
        }


def _clamp(value: Any, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = minimum
    return max(minimum, min(maximum, number))


# ---------------------------------------------------------------------------
# probe：从经验生成确定性检查项 + 执行
# ---------------------------------------------------------------------------
def probes_from_lessons(lessons: Iterable[Any] | None) -> list[dict[str, Any]]:
    """把经验上的 probe 提出来（去重、校验、附 lesson_id）；非法 probe 跳过。"""
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, Any, str]] = set()
    for item in lessons or []:
        if isinstance(item, Lesson):
            probe_raw = item.probe
            lesson_id = item.id
        elif isinstance(item, Mapping):
            probe_raw = item.get("probe")
            lesson_id = str(item.get("id") or "")
        else:
            continue
        probe = _normalize_probe(probe_raw)
        if not probe:
            continue
        key = (probe["name"], probe["glob"], probe["pattern"], probe["mode"])
        if key in seen:
            continue
        seen.add(key)
        result.append({**probe, "lesson_id": lesson_id})
    return result


def _finding(lesson_id: str, name: str, file: str, line: int, message: str) -> dict[str, Any]:
    return {
        "lesson_id": str(lesson_id),
        "name": str(name),
        "file": str(file),
        "line": int(line),
        "message": str(message),
    }


def _iter_glob_files(root: Path, pattern: str) -> list[Path]:
    """glob 匹配到的文件（排序稳定；跳过目录与不可读路径）。"""
    try:
        candidates = sorted(root.glob(pattern))
    except (ValueError, OSError):
        return []
    files: list[Path] = []
    for path in candidates:
        try:
            if path.is_file():
                files.append(path)
        except OSError:
            continue
    return files


def _read_text_limited(path: Path) -> str | None:
    """读取文本（限大小/容错编码）；二进制或无内容返回 None。"""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", "replace")


def _run_probe(root: Path, probe: Mapping[str, Any]) -> list[dict[str, Any]]:
    """执行单个 probe，返回 findings（确定性、只读）。"""
    lesson_id = str(probe.get("lesson_id") or "")
    name = str(probe.get("name") or "probe")
    glob = str(probe.get("glob") or "")
    mode = str(probe.get("mode") or "")
    message = str(probe.get("message") or "")
    pattern = probe.get("pattern")
    files = _iter_glob_files(root, glob)
    findings: list[dict[str, Any]] = []

    def _rel(path: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.as_posix()

    if pattern is None:
        if mode == "present" and not files:
            findings.append(
                _finding(lesson_id, name, "", 0, message or f"应存在的文件缺失（glob={glob}）")
            )
        elif mode == "absent":
            for path in files[:MAX_FINDINGS]:
                findings.append(
                    _finding(lesson_id, name, _rel(path), 0, message or f"不应存在的文件出现了（glob={glob}）")
                )
        return findings

    try:
        regex = re.compile(str(pattern), re.MULTILINE)
    except re.error:
        return findings  # 非法正则：跳过（坏数据不抛）
    matched_any = False
    for path in files:
        text = _read_text_limited(path)
        if text is None:
            continue
        for match in regex.finditer(text):
            matched_any = True
            line = text.count("\n", 0, match.start()) + 1
            if mode == "absent":
                findings.append(
                    _finding(lesson_id, name, _rel(path), line, message or f"命中禁止模式：{pattern}")
                )
                if len(findings) >= MAX_FINDINGS:
                    return findings
        if len(findings) >= MAX_FINDINGS:
            return findings
    if mode == "present" and not matched_any:
        findings.append(
            _finding(lesson_id, name, "", 0, message or f"应存在的模式缺失（pattern={pattern}）")
        )
    return findings


def run_probes(workspace: str | Path, lessons: Iterable[Any] | None = None) -> dict[str, Any]:
    """在 workspace 上跑经验检查项（只读、确定性 regex；不执行任何代码）。

    返回：{"checked": int, "findings": [{lesson_id,name,file,line,message}], "hits": int}
    - lessons 为 None 时从默认 LessonStore 召回（失败则空跑，绝不抛）；
    - workspace 不接受非目录（抛 FileNotFoundError，属于调用方参数错误）。
    """
    root = Path(workspace).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(f"工作区不存在或不是目录: {root}")
    root = root.resolve()
    selected: Iterable[Any] = lessons or []
    if lessons is None:
        try:
            store = LessonStore()
            try:
                selected = store.recall(limit=50)
            finally:
                store.close()
        except Exception:  # noqa: BLE001 - 经验库不可用 → 空跑
            selected = []
    probes = probes_from_lessons(selected)
    findings: list[dict[str, Any]] = []
    checked = 0
    for probe in probes:
        try:
            results = _run_probe(root, probe)
        except Exception:  # noqa: BLE001 - 单个 probe 坏数据不影响其它检查
            results = []
        checked += 1
        findings.extend(results)
        if len(findings) >= MAX_FINDINGS:
            break
    findings.sort(key=lambda item: (item["lesson_id"], item["name"], item["file"], item["line"], item["message"]))
    return {"checked": checked, "findings": findings[:MAX_FINDINGS], "hits": len(findings[:MAX_FINDINGS])}
