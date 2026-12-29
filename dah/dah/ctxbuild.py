"""上下文重建包（OWNED BY teammate: calc-ctx）。

职责：把「任务 / 硬约束 / 工作区地图 / 账本 / 经验 / 教训 / 规格 / 待办」压成一份
**≤ budget_chars 的 markdown 上下文包**，让 DAH/小模型在“上下文不够、理解不了任务”时
主动调用，而不是整段粘贴历史。

契约来源：`data/toolgroup_v2_contract.md` 第 4 节（冻结版）。
对外 API：
    build(*, task="", workspace="", budget_chars=4000, sections=None) -> dict
    resume(workspace, *, budget_chars=3000) -> dict
    boost(task, *, workspace="", limit=3, budget_chars=600) -> dict
    round_pack(facts=None, *, workspace="", round_no=None, budget_chars=600, budget_tokens=None) -> dict
    SECTIONS = ("task","constraints","map","ledger","experience","lessons","spec","open")

设计约定：
- 纯 stdlib；不 import `dah.mcp_server` / `dah.toolgroup`；**绝不 print 到 stdout**（MCP stdio 会污染）；
- 依赖 `dah.codeops` / `dah.experag` 由其他 teammate 并行开发：缺失时**优雅降级**
  （该段记入 dropped=["map:module-missing"] / ["experience:module-missing"]，ok 仍为 True）；
- 既有模块只读公开 API：`dah.context.*` / `dah.experience` / `dah.reflection` / `dah.bigproject`；
- 最终 `pack` 长度必须真的 ≤ budget_chars（留 20 字符余量；按
  open→spec→lessons→map→experience→ledger 顺序丢段，丢完重算；极端情况硬截断）；
- 任何一段取不到数据 → 跳过并记 `dropped`，不写“无数据”占位；
- 数据源路径集中在模块级常量（`CTX_DB` / `EXP_DB` / `LESSONS_DB` / `EXPERAG_DB`），
  测试可 monkeypatch 到 tmp_path，不触碰真实 `data/`。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import paths, util

__all__ = ["build", "resume", "boost", "round_pack", "SECTIONS"]

#: 上下文包的 8 个来源段（顺序即渲染顺序）
SECTIONS: tuple[str, ...] = (
    "task",
    "constraints",
    "map",
    "ledger",
    "experience",
    "lessons",
    "spec",
    "open",
)

#: 段名 → 中文标题（Lead 冻结口径）
SECTION_TITLES: dict[str, str] = {
    "task": "任务",
    "constraints": "约束",
    "map": "工作区",
    "ledger": "账本",
    "experience": "经验",
    "lessons": "教训",
    "spec": "规格",
    "open": "待办",
}

#: 续跑包段名 → 标题
RESUME_TITLES: dict[str, str] = {
    "state": "状态",
    "changed": "最近改动",
    "lessons": "教训",
}

#: 超预算时的丢段顺序（task/constraints 永不因预算丢弃）
DROP_ORDER: tuple[str, ...] = ("open", "spec", "lessons", "map", "experience", "ledger")
#: 续跑包丢段顺序（状态段最后丢）
RESUME_DROP_ORDER: tuple[str, ...] = ("lessons", "changed", "state")

#: 预算保留余量（最终长度尽量 ≤ budget-20）
RESERVE_CHARS = 20
#: task 段最大字符数
TASK_CLIP = 300
#: 单条 bullet 最大字符数
ITEM_CLIP = 160
#: 各段条数上限
MAX_ITEMS: dict[str, int] = {
    "task": 1,
    "constraints": 5,
    "map": 12,
    "ledger": 6,
    "experience": 4,
    "lessons": 4,
    "spec": 10,
    "open": 6,
}

#: 数据源路径（测试 monkeypatch 用；生产默认 data/ 下）
CTX_DB: Path = paths.CTX_DB
EXP_DB: Path = paths.EXP_DB
LESSONS_DB: Path = paths.DATA_DIR / "lessons.db"
EXPERAG_DB: Path = paths.DATA_DIR / "experag.db"

#: 硬约束关键词（task 句子命中即视为约束）
CONSTRAINT_KEYWORDS: tuple[str, ...] = (
    "不要",
    "必须",
    "禁止",
    "只",
    "仅",
    "限制",
    "≤",
    "<=",
    "最多",
    "至少",
    "不能",
    "不许",
    "须",
)

#: 规格文件候选（相对 workspace）
SPEC_CANDIDATES: tuple[str, ...] = ("SPEC.md", "spec.md", "docs/SPEC.md", "docs/spec.md")
#: 扫描“最近改动”时忽略的目录
IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules", ".dah", ".guard", "data"}
)
#: 最近改动关注的扩展名
CHANGED_SUFFIXES: tuple[str, ...] = (".py", ".md", ".txt", ".bat", ".ps1", ".json", ".toml", ".cfg", ".ini")


# ---------------------------------------------------------------------------
# 基础工具（全部容错，不抛）
# ---------------------------------------------------------------------------
def _text(value: Any) -> str:
    """归一成单行文本（空白折叠 + 换行压成空格；保留中文标点，保证 task 段保真）。"""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\u3000", " ")).strip()


def _clip(value: Any, limit: int = ITEM_CLIP) -> str:
    """裁成单行短文本（换行压成空格），保证 bullet 不破坏 markdown 结构。"""
    text = _text(value)
    if len(text) > limit:
        return text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _dedupe(items: Iterable[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _line_count(path: Path) -> int:
    try:
        return len(util.read_text(path).splitlines())
    except OSError:  # pragma: no cover - 防御
        return 0


def _clamp(value: Any, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = minimum
    return max(minimum, min(maximum, number))


def _load_codeops() -> Any:
    """按需加载并行开发的 dah.codeops；缺失/坏掉都返回 None（优雅降级）。"""
    try:
        from . import codeops  # type: ignore[attr-defined]

        return codeops
    except Exception:  # noqa: BLE001 - ImportError 及其它导入期异常都降级
        return None


def _load_experag() -> Any:
    """按需加载并行开发的 dah.experag；缺失/坏掉都返回 None（优雅降级）。"""
    try:
        from . import experag  # type: ignore[attr-defined]

        return experag
    except Exception:  # noqa: BLE001
        return None


def _log(message: str) -> None:
    """调试日志只走 stderr（stdout 是 MCP 协议帧，绝不能污染）。"""
    try:
        print(f"[ctxbuild] {message}", file=sys.stderr)
    except (ValueError, OSError):  # pragma: no cover - stderr 被关闭
        pass


# ---------------------------------------------------------------------------
# 各段收集器：返回 (items, source, dropped_reason)
#   - items 非空表示该段有内容；source 记录来源；dropped_reason 为空表示成功
# ---------------------------------------------------------------------------
def _collect_task(task: str) -> tuple[list[str], dict[str, str] | None, str]:
    text = _text(task)
    if not text:
        return [], None, "task"
    return [util.clip(text, TASK_CLIP)], {"kind": "task", "ref": "inline"}, ""


def _task_sentences(task: str) -> list[str]:
    parts = re.split(r"[。；;！!？?\n]+", _text(task))
    return [part.strip() for part in parts if part.strip()]


def _collect_constraints(task: str) -> tuple[list[str], dict[str, str] | None, str]:
    """从 task 句子 + 账本 constraint 事实里抽硬约束（≤5 条）。"""
    items: list[str] = []
    for sentence in _task_sentences(task):
        if any(keyword in sentence for keyword in CONSTRAINT_KEYWORDS):
            items.append(_clip(sentence))
        if len(items) >= MAX_ITEMS["constraints"]:
            break
    source: dict[str, str] | None = {"kind": "task", "ref": "inline"} if items else None
    if task and Path(CTX_DB).is_file():
        try:
            from .context import ContextStore

            store = ContextStore(CTX_DB)
            try:
                facts = store.search(task, limit=3, kinds=["constraint"])
            finally:
                store.close()
            for fact in facts:
                items.append(_clip(fact.text or f"{fact.key}={fact.value}"))
            if facts:
                source = {"kind": "context.constraint", "ref": str(CTX_DB)}
        except Exception:  # noqa: BLE001 - 账本不可用不影响其它段
            pass
    items = _dedupe(items)[: MAX_ITEMS["constraints"]]
    return (items, source, "") if items else ([], None, "constraints")


def _collect_map(workspace: str) -> tuple[list[str], dict[str, str] | None, str]:
    """工作区结构地图（依赖 dah.codeops；缺失 → map:module-missing）。"""
    if not workspace:
        return [], None, "map"
    root = Path(workspace).expanduser()
    if not root.is_dir():
        return [], None, "map"
    codeops = _load_codeops()
    if codeops is None:
        return [], None, "map:module-missing"
    try:
        data = codeops.map_workspace(str(root))
    except Exception:  # noqa: BLE001 - codeops 内部失败 → 跳过该段
        return [], None, "map"
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list):
        return [], None, "map"
    items: list[str] = []
    for entry in files[: MAX_ITEMS["map"]]:
        if not isinstance(entry, dict):
            continue
        path = _text(entry.get("path"))
        if not path:
            continue
        lines = entry.get("lines")
        items.append(f"{path} ({lines} 行)" if lines not in (None, "") else path)
    if not items:
        return [], None, "map"
    return items, {"kind": "codeops.map_workspace", "ref": str(root)}, ""


def _collect_ledger(task: str) -> tuple[list[str], dict[str, str] | None, str]:
    """持久账本（ContextStore FTS）按任务检索的事实（≤6 条）。"""
    if not task or not Path(CTX_DB).is_file():
        return [], None, "ledger"
    try:
        from .context import ContextStore

        store = ContextStore(CTX_DB)
        try:
            facts = store.search(task, limit=MAX_ITEMS["ledger"])
        finally:
            store.close()
    except Exception:  # noqa: BLE001 - DB 损坏/表缺失 → 跳过
        return [], None, "ledger"
    items = [
        _clip(f"[{fact.kind}] {fact.text or (fact.key + '=' + fact.value)}")
        for fact in facts
    ]
    items = _dedupe(items)
    return (items, {"kind": "context.store", "ref": str(CTX_DB)}, "") if items else ([], None, "ledger")


def _experag_search(task: str, *, kind: str = "", limit: int = 4) -> list[dict[str, Any]]:
    """在**显式 EXPERAG_DB** 上做经验 RAG 检索（绝不使用 experag 模块级 DB_PATH 全局库）。

    - 模块缺失 / 库文件不存在 → []（不打开、不创建空库，避免副作用）；
    - 用 `with open_experag(EXPERAG_DB)` 保证连接关闭（ExperRag 支持上下文管理器）；
    - 注意：instance.search 返回 hits 列表（list），模块级 experag.search 才返回 dict。
    """
    experag = _load_experag()
    if experag is None or not task:
        return []
    db_path = Path(EXPERAG_DB)
    if not db_path.is_file():
        return []
    try:
        with experag.open_experag(db_path) as rag:
            hits = rag.search(task, kind=kind, limit=limit)
    except Exception:  # noqa: BLE001 - 库损坏/接口变化 → 当没数据，不 raise
        return []
    return [hit for hit in (hits or []) if isinstance(hit, dict)]


def _experience_items_from_experag(hits: Iterable[Any]) -> list[str]:
    items: list[str] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = _text(hit.get("title") or hit.get("kind") or "经验")
        text = _text(hit.get("text"))
        items.append(_clip(f"[{title}] {text}") if text else _clip(title))
        if len(items) >= MAX_ITEMS["experience"]:
            break
    return items


def _lesson_items_from_experag(hits: Iterable[Any], *, limit: int | None = None) -> list[str]:
    """experag 教训文档 → bullet 文本（[教训] title：text）。"""
    cap = MAX_ITEMS["lessons"] if limit is None else max(1, limit)
    items: list[str] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = _text(hit.get("title"))
        text = _text(hit.get("text"))
        items.append(_clip(f"[教训] {title}：{text}" if text else f"[教训] {title}"))
        if len(items) >= cap:
            break
    return _dedupe(items)


def _collect_experience(task: str) -> tuple[list[str], dict[str, str] | None, str]:
    """经验段：优先 experag RAG（显式 EXPERAG_DB）；退化为 ExperienceStore 检索。"""
    experag_module = _load_experag()
    items = _experience_items_from_experag(_experag_search(task, limit=MAX_ITEMS["experience"]))
    if items:
        return items, {"kind": "experag.search", "ref": str(EXPERAG_DB)}, ""
    if not Path(EXP_DB).is_file():
        reason = "experience:module-missing" if experag_module is None else "experience"
        return [], None, reason
    try:
        from .experience import ExperienceStore

        store = ExperienceStore(EXP_DB)
        try:
            entries = store.search(task, limit=MAX_ITEMS["experience"])
        finally:
            store.close()
    except Exception:  # noqa: BLE001
        return [], None, "experience"
    fallback_items: list[str] = []
    for entry in entries:
        strategy = _text(getattr(entry, "strategy", ""))
        prevention = _text(getattr(entry, "failure_prevention", "")) or _text(getattr(entry, "conditions", ""))
        task_type = _text(getattr(entry, "task_type", ""))
        if not strategy and not prevention:
            continue
        prefix = f"[{task_type}] " if task_type else ""
        fallback_items.append(_clip(f"{prefix}{strategy}：{prevention}" if prevention else f"{prefix}{strategy}"))
        if len(fallback_items) >= MAX_ITEMS["experience"]:
            break
    fallback_items = _dedupe(fallback_items)
    if fallback_items:
        return fallback_items, {"kind": "experience.store", "ref": str(EXP_DB)}, ""
    return [], None, "experience:module-missing" if experag_module is None else "experience"


def _lesson_line(lesson: Any) -> str:
    error_class = _text(getattr(lesson, "error_class", "")) or "unknown"
    cause = _text(getattr(lesson, "root_cause", "")) or _text(getattr(lesson, "signature", ""))
    fix = _text(getattr(lesson, "fix", ""))
    text = f"[{error_class}] {cause}"
    if fix:
        text = f"{text} → {fix}"
    return _clip(text)


def _collect_lessons(task: str) -> tuple[list[str], dict[str, str] | None, str]:
    """教训段：优先 experag kind=lesson（显式 EXPERAG_DB）；退化为 LessonStore 召回（≤4 条）。"""
    items = _lesson_items_from_experag(
        _experag_search(task, kind="lesson", limit=MAX_ITEMS["lessons"])
    )
    if items:
        return items, {"kind": "experag.lesson", "ref": str(EXPERAG_DB)}, ""
    if not Path(LESSONS_DB).is_file():
        return [], None, "lessons"
    try:
        from .reflection import LessonStore

        store = LessonStore(LESSONS_DB)
        try:
            lessons = store.recall(limit=MAX_ITEMS["lessons"])
        finally:
            store.close()
    except Exception:  # noqa: BLE001
        return [], None, "lessons"
    items = _dedupe([_lesson_line(lesson) for lesson in lessons])
    return (items, {"kind": "reflection.lessons", "ref": str(LESSONS_DB)}, "") if items else ([], None, "lessons")


def _collect_spec(workspace: str) -> tuple[list[str], dict[str, str] | None, str]:
    """规格要点：workspace 下 SPEC.md/spec.md/docs/SPEC.md 的前 40 行（取 ≤10 条）。"""
    if not workspace:
        return [], None, "spec"
    root = Path(workspace).expanduser()
    if not root.is_dir():
        return [], None, "spec"
    target: Path | None = None
    for candidate in SPEC_CANDIDATES:
        path = root / candidate
        if path.is_file():
            target = path
            break
    if target is None:
        return [], None, "spec"
    try:
        lines = util.read_text(target).splitlines()[:40]
    except OSError:  # pragma: no cover - 防御
        return [], None, "spec"
    items: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("```", "~~~", "<!--")):
            continue
        stripped = re.sub(r"^#{1,6}\s*", "", stripped)
        stripped = re.sub(r"^[-*+]\s+", "", stripped)
        stripped = re.sub(r"^>\s*", "", stripped)
        if not stripped:
            continue
        items.append(_clip(stripped, 120))
        if len(items) >= MAX_ITEMS["spec"]:
            break
    if not items:
        return [], None, "spec"
    return items, {"kind": "workspace.spec", "ref": str(target.relative_to(root).as_posix())}, ""


def _collect_open(workspace: str) -> tuple[list[str], dict[str, str] | None, str]:
    """待办段：workspace/.dah/state.json 的 next_action + 未完成里程碑（≤6 条）。"""
    if not workspace:
        return [], None, "open"
    root = Path(workspace).expanduser()
    if not root.is_dir():
        return [], None, "open"
    state_path = root / ".dah" / "state.json"
    if not state_path.is_file():
        return [], None, "open"
    payload = _read_json(state_path, None)
    if not isinstance(payload, dict):
        return [], None, "open"
    items: list[str] = []
    next_action = _text(payload.get("next_action"))
    if next_action:
        items.append(_clip(f"下一步：{next_action}", 140))
    milestones = payload.get("milestones")
    if isinstance(milestones, list):
        for milestone in milestones:
            if not isinstance(milestone, dict):
                continue
            status = _text(milestone.get("status"))
            if not status or status in ("passed", "ok", "success", "done"):
                continue
            seq = milestone.get("seq", "?")
            detail = _text(milestone.get("detail"))
            items.append(_clip(f"里程碑 L{seq}：{status}" + (f"（{detail}）" if detail else ""), 140))
    elif isinstance(milestones, dict):
        failed = int(milestones.get("failed") or 0)
        pending = int(milestones.get("pending") or 0)
        if failed or pending:
            items.append(f"里程碑：失败 {failed} / 待跑 {pending}（共 {int(milestones.get('total') or 0)}）")
    items = _dedupe(items)[: MAX_ITEMS["open"]]
    return (items, {"kind": "bigproject.state", "ref": str(state_path)}, "") if items else ([], None, "open")


# ---------------------------------------------------------------------------
# 渲染 / 预算裁剪 / 结果组装
# ---------------------------------------------------------------------------
def _render_section(name: str, items: Sequence[str], titles: dict[str, str]) -> str:
    title = titles.get(name, name)
    lines = [f"## {title}"]
    lines.extend(f"- {_clip(item)}" for item in items)
    return "\n".join(lines)


def _assemble(
    present: dict[str, list[str]],
    sources: dict[str, dict[str, str]],
    titles: dict[str, str],
    budget_chars: int,
    dropped: list[str],
    drop_order: Sequence[str],
    notes: list[str],
) -> tuple[str, list[dict[str, Any]], list[dict[str, str]]]:
    """渲染 + 按预算丢段 + 硬截断；返回 (pack, sections, used_sources)。"""
    budget = _clamp(budget_chars, 1, 10_000_000)
    target = budget - RESERVE_CHARS if budget > RESERVE_CHARS * 2 else budget

    def render() -> str:
        parts = [
            _render_section(name, items, titles)
            for name, items in present.items()
            if items
        ]
        return "\n\n".join(parts)

    pack = render()
    for name in drop_order:
        if len(pack) <= target:
            break
        if name in present:
            del present[name]
            dropped.append(name)
            pack = render()
    if len(pack) > target:
        # 极端预算：所有可丢段都丢了仍超 → 硬截断（保证契约“长度真的 ≤ budget”）
        pack = pack[:target].rstrip()
        notes.append("truncated")
    sections = [
        {"name": name, "chars": len(_render_section(name, items, titles)), "items": len(items)}
        for name, items in present.items()
        if items
    ]
    used_sources: list[dict[str, str]] = []
    seen_sources: set[tuple[str, str]] = set()
    for name in present:
        source = sources.get(name)
        if not source:
            continue
        key = (str(source.get("kind") or ""), str(source.get("ref") or ""))
        if key in seen_sources:
            continue
        seen_sources.add(key)
        used_sources.append(source)
    return pack, sections, used_sources


def _normalize_sections(sections: Sequence[str] | None) -> list[str]:
    """把请求的段名归一为契约顺序；None/空 → 全部 8 段。"""
    if not sections:
        return list(SECTIONS)
    wanted = {str(item) for item in sections}
    return [name for name in SECTIONS if name in wanted]


def _note_text(notes: Sequence[str], *, pack: str) -> str:
    merged = _dedupe([note for note in notes if note])
    if not pack and "no-context" not in merged:
        merged.append("no-context")
    return "；".join(merged)


# ---------------------------------------------------------------------------
# build：完整上下文包
# ---------------------------------------------------------------------------
def build(
    *,
    task: str = "",
    workspace: str = "",
    budget_chars: int = 4000,
    sections: Sequence[str] | None = None,
) -> dict[str, Any]:
    """构建 ≤ budget_chars 的上下文包（8 段可选、按需丢弃、优雅降级）。

    返回：{"ok","pack":markdown,"sections":[{name,chars,items}],"dropped":[原因...],
           "sources":[{kind,ref}],"note"}
    """
    try:
        return _build_impl(
            task=task,
            workspace=workspace,
            budget_chars=budget_chars,
            sections=sections,
        )
    except Exception as exc:  # noqa: BLE001 - 契约：报错降级成 ok=False，不 raise 到调用方
        return {
            "ok": False,
            "pack": "",
            "sections": [],
            "dropped": ["error"],
            "sources": [],
            "note": f"{type(exc).__name__}: {exc}",
        }


def _build_impl(*, task: str, workspace: str, budget_chars: int, sections: Sequence[str] | None) -> dict[str, Any]:
    task_text = _text(task)
    workspace_text = _text(workspace)
    requested = _normalize_sections(sections)
    collectors: dict[str, Any] = {
        "task": lambda: _collect_task(task_text),
        "constraints": lambda: _collect_constraints(task_text),
        "map": lambda: _collect_map(workspace_text),
        "ledger": lambda: _collect_ledger(task_text),
        "experience": lambda: _collect_experience(task_text),
        "lessons": lambda: _collect_lessons(task_text),
        "spec": lambda: _collect_spec(workspace_text),
        "open": lambda: _collect_open(workspace_text),
    }
    present: dict[str, list[str]] = {}
    sources: dict[str, dict[str, str]] = {}
    dropped: list[str] = []
    notes: list[str] = []
    for name in requested:
        try:
            items, source, reason = collectors[name]()
        except Exception:  # noqa: BLE001 - 单段失败不影响其它段
            items, source, reason = [], None, name
        if items:
            present[name] = items
            if source:
                sources[name] = source
        else:
            dropped.append(reason or name)
    # 经验段若走了 ExperienceStore 兜底，note 里标注（不写进 dropped，因为段有内容）
    if "experience" in present and sources.get("experience", {}).get("kind") == "experience.store":
        notes.append("experience:fallback")
    pack, used_sections, used_sources = _assemble(
        present,
        sources,
        SECTION_TITLES,
        budget_chars,
        dropped,
        DROP_ORDER,
        notes,
    )
    return {
        "ok": True,
        "pack": pack,
        "sections": used_sections,
        "dropped": _dedupe(dropped),
        "sources": used_sources,
        "note": _note_text(notes, pack=pack),
    }


# ---------------------------------------------------------------------------
# resume：断点续跑包
# ---------------------------------------------------------------------------
def _recent_changed(root: Path) -> list[str]:
    """最近改动：优先用 .dah/state.json 的 files；否则按 mtime 取工作区前 5 个文件。"""
    state_path = root / ".dah" / "state.json"
    payload = _read_json(state_path, None) if state_path.is_file() else None
    paths_list: list[str] = []
    if isinstance(payload, dict):
        recorded = payload.get("files")
        if isinstance(recorded, list):
            paths_list = [_text(item) for item in recorded if _text(item)]
    if not paths_list:
        candidates: list[tuple[float, str]] = []
        try:
            for path in root.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in CHANGED_SUFFIXES:
                    continue
                relative = path.relative_to(root)
                if any(part in IGNORED_DIRS for part in relative.parts[:-1]):
                    continue
                try:
                    candidates.append((path.stat().st_mtime, relative.as_posix()))
                except OSError:
                    continue
        except OSError:  # pragma: no cover - 防御
            candidates = []
        candidates.sort(key=lambda item: (-item[0], item[1]))
        paths_list = [name for _, name in candidates[:5]]
    items: list[str] = []
    for relative in paths_list[:5]:
        path = root / relative
        if path.is_file():
            items.append(_clip(f"{relative}（{_line_count(path)} 行）", 120))
        else:
            items.append(_clip(relative, 120))
    return _dedupe(items)


def _resume_lessons(next_action: str) -> list[str]:
    """相关教训：优先 experag kind=lesson（显式 EXPERAG_DB）；否则 LessonStore 召回（≤3）。"""
    items = _lesson_items_from_experag(_experag_search(next_action, kind="lesson", limit=3), limit=3)
    if items:
        return items
    if not Path(LESSONS_DB).is_file():
        return []
    try:
        from .reflection import LessonStore

        store = LessonStore(LESSONS_DB)
        try:
            return _dedupe([_lesson_line(lesson) for lesson in store.recall(limit=3)])
        finally:
            store.close()
    except Exception:  # noqa: BLE001
        return []


def resume(workspace: str, *, budget_chars: int = 3000) -> dict[str, Any]:
    """续跑包：状态（phase/next_action/里程碑）+ 最近改动 + 相关教训，≤ budget_chars。"""
    try:
        return _resume_impl(workspace=workspace, budget_chars=budget_chars)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "pack": "",
            "sections": [],
            "dropped": ["error"],
            "sources": [],
            "note": f"{type(exc).__name__}: {exc}",
        }


def _resume_impl(*, workspace: str, budget_chars: int) -> dict[str, Any]:
    workspace_text = _text(workspace)
    root = Path(workspace_text).expanduser() if workspace_text else None
    if root is None or not root.is_dir():
        return {
            "ok": True,
            "pack": "",
            "sections": [],
            "dropped": ["workspace"],
            "sources": [],
            "note": "workspace-missing",
        }
    present: dict[str, list[str]] = {}
    sources: dict[str, dict[str, str]] = {}
    dropped: list[str] = []
    notes: list[str] = []

    state_path = root / ".dah" / "state.json"
    payload = _read_json(state_path, None) if state_path.is_file() else None
    next_action = ""
    if isinstance(payload, dict):
        items: list[str] = []
        project_key = _text(payload.get("project_key"))
        phase = _text(payload.get("phase"))
        status = _text(payload.get("status"))
        next_action = _text(payload.get("next_action"))
        if project_key:
            items.append(_clip(f"项目：{project_key}", 100))
        if phase or status:
            items.append(_clip(f"阶段：{phase or '?'} / 状态：{status or '?'}", 120))
        if next_action:
            items.append(_clip(f"下一步：{next_action}", 140))
        milestones = payload.get("milestones")
        if isinstance(milestones, list):
            for milestone in milestones[:12]:
                if not isinstance(milestone, dict):
                    continue
                seq = milestone.get("seq", "?")
                milestone_status = _text(milestone.get("status")) or "unknown"
                items.append(_clip(f"里程碑 L{seq}：{milestone_status}", 100))
        items = _dedupe(items)
        if items:
            present["state"] = items
            sources["state"] = {"kind": "bigproject.state", "ref": str(state_path)}
    if "state" not in present:
        dropped.append("state")

    changed = _recent_changed(root)
    if changed:
        present["changed"] = changed
        sources["changed"] = {"kind": "workspace.recent", "ref": str(root)}
    else:
        dropped.append("changed")

    lessons = _resume_lessons(next_action)
    if lessons:
        present["lessons"] = lessons
        sources["lessons"] = {"kind": "reflection.lessons", "ref": str(LESSONS_DB)}
    else:
        dropped.append("lessons")

    pack, used_sections, used_sources = _assemble(
        present,
        sources,
        RESUME_TITLES,
        budget_chars,
        dropped,
        RESUME_DROP_ORDER,
        notes,
    )
    return {
        "ok": True,
        "pack": pack,
        "sections": used_sections,
        "dropped": _dedupe(dropped),
        "sources": used_sources,
        "note": _note_text(notes, pack=pack),
    }


# ---------------------------------------------------------------------------
# boost：廉价上下文补充（只查账本/经验/教训，不扫盘）
# ---------------------------------------------------------------------------
def boost(
    task: str,
    *,
    workspace: str = "",
    limit: int = 3,
    budget_chars: int = 600,
) -> dict[str, Any]:
    """廉价上下文补充：只查账本/经验/教训（不扫盘），返回 ≤limit 行，目标 <200ms。

    返回：{"ok","lines":[str...],"sources":[{kind,ref}],"hits":n}
    """
    started = time.perf_counter()
    try:
        task_text = _text(task)
        limit_value = _clamp(limit, 1, 10)
        budget = _clamp(budget_chars, 80, 20_000)
        candidates: list[tuple[str, dict[str, str]]] = []

        # 1) 账本（需要 task；DB 不存在则不打开，避免创建空库）
        if task_text and Path(CTX_DB).is_file():
            try:
                from .context import ContextStore

                store = ContextStore(CTX_DB)
                try:
                    facts = store.search(task_text, limit=limit_value)
                finally:
                    store.close()
                for fact in facts:
                    line = _clip(f"[账本] [{fact.kind}] {fact.text or (fact.key + '=' + fact.value)}", 140)
                    candidates.append((line, {"kind": "context.store", "ref": str(CTX_DB)}))
            except Exception:  # noqa: BLE001
                pass

        # 2) 经验（experag 优先，显式 EXPERAG_DB；退化 ExperienceStore；都不存在就跳过）
        experag_hits = _experag_search(task_text, limit=limit_value)
        for hit in experag_hits:
            title = _text(hit.get("title"))
            text = _text(hit.get("text"))
            candidates.append(
                (_clip(f"[经验] {title}：{text}", 140), {"kind": "experag.search", "ref": str(EXPERAG_DB)})
            )
        if not experag_hits and Path(EXP_DB).is_file():
            try:
                from .experience import ExperienceStore

                store = ExperienceStore(EXP_DB)
                try:
                    entries = store.search(task_text, limit=limit_value)
                finally:
                    store.close()
                for entry in entries:
                    strategy = _text(getattr(entry, "strategy", ""))
                    prevention = _text(getattr(entry, "failure_prevention", ""))
                    candidates.append(
                        (_clip(f"[经验] {strategy}：{prevention}" if prevention else f"[经验] {strategy}", 140),
                         {"kind": "experience.store", "ref": str(EXP_DB)})
                    )
            except Exception:  # noqa: BLE001
                pass

        # 3) 教训（LessonStore；DB 不存在则不创建）
        if Path(LESSONS_DB).is_file():
            try:
                from .reflection import LessonStore

                store = LessonStore(LESSONS_DB)
                try:
                    lessons = store.recall(limit=limit_value)
                finally:
                    store.close()
                for lesson in lessons:
                    candidates.append((_clip(f"[教训] {_lesson_line(lesson)}", 140), {"kind": "reflection.lessons", "ref": str(LESSONS_DB)}))
            except Exception:  # noqa: BLE001
                pass

        # 去重 + 截断到 limit 行
        lines: list[str] = []
        used_sources: list[dict[str, str]] = []
        seen: set[str] = set()
        for line, source in candidates:
            if not line or line in seen:
                continue
            seen.add(line)
            lines.append(line)
            if source not in used_sources:
                used_sources.append(source)
            if len(lines) >= limit_value:
                break

        # 预算硬约束：总长 ≤ budget
        while lines and len("\n".join(lines)) > budget:
            lines.pop()
        if lines:
            joined = "\n".join(lines)
            if len(joined) > budget:
                lines = [joined[:budget]]
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if elapsed_ms > 200:  # 只写 stderr，不污染结果
            _log(f"boost 耗时 {elapsed_ms}ms（目标 <200ms）")
        return {"ok": True, "lines": lines, "sources": used_sources, "hits": len(lines)}
    except Exception as exc:  # noqa: BLE001 - 契约：不 raise
        _log(f"boost 失败: {type(exc).__name__}: {exc}")
        return {"ok": False, "lines": [], "sources": [], "hits": 0}


# ---------------------------------------------------------------------------
# round_pack：本轮压缩块（每做完一轮工作，把本轮上下文压成可粘贴的固定小块）
#
# 与 build / resume / boost 完全独立：不改它们的行为，也不共享内部状态；
# 只复用同文件的 `_text` / `_clip` / `_dedupe` / `_log`；账本复用
# `dah.context.ledger.Ledger`（JSONL 追加写，与其它账本同格式，不改写既有内容）。
#
# 契约（冻结）：
#     round_pack(facts=None, *, workspace="", round_no=None,
#                budget_chars=600, budget_tokens=None) -> dict
# 返回：{"ok","pack","chars","est_tokens","buckets","dropped"}；
# 输入非法 → {"ok": False, "error": "中文原因"}（绝不抛异常）。
#
# 分桶（渲染顺序固定）：本轮 → 改动 → 证据 → 决策/未决 → 坑；
# 预算不够时按「本轮 → 改动 → 证据 → 坑 → 决策/未决」裁（决策最后裁），
# 被裁的桶追加一行 `…(裁掉 N 行)`，不静默丢弃。
# ---------------------------------------------------------------------------
#: 本轮账本（JSONL 追加；测试 monkeypatch 到 tmp_path，不碰真实 data/）
ROUND_LEDGER: Path = paths.DATA_DIR / "round_ledger.jsonl"

#: 句首桶名前缀 → 桶（写了「决策：」「坑：」就必须进对应桶）
ROUND_HEAD_BUCKET: dict[str, str] = {
    "决策": "决策/未决",
    "决议": "决策/未决",
    "未决": "决策/未决",
    "结论": "决策/未决",
    "改动": "改动",
    "证据": "证据",
    "坑": "坑",
    "陷阱": "坑",
    "教训": "坑",
}

#: 桶名（渲染顺序固定，不得重排）
#: 「其它」是**兜底桶**：第 41 轮实测发现 `_rp_classify` 认不出的事实会被 `continue` **静默丢弃**
#: （12 条纯叙述事实只留下 1 条，而 dropped 仍是 0）。压缩的目的就是不丢信息，
#: 认不出桶不等于不重要——统一收进「其它」，真被预算裁掉时也照实报数。
ROUND_BUCKETS: tuple[str, ...] = ("本轮", "改动", "证据", "决策/未决", "坑", "其它")
#: 预算不够时的裁剪顺序（本轮最先裁，「其它」次之，决策/未决最后裁）
ROUND_DROP_ORDER: tuple[str, ...] = ("本轮", "其它", "改动", "证据", "坑", "决策/未决")

#: 「本轮」目标短句上限
ROUND_GOAL_CLIP = 60
#: 单行最大字符数
ROUND_LINE_CLIP = 200
#: budget_chars 上限（防御离谱入参）
ROUND_MAX_BUDGET = 1_000_000
#: budget_chars 缺省值
ROUND_DEFAULT_BUDGET = 600

#: 决策/未决关键词（命中即进该桶，优先于其它桶）
#: 除「决定/采用/…」外，硬约束（必须/禁止/…）也算决策类——一轮的结论与不可让步项丢了，
#: 下一轮就得重新推一遍（见 scripts/bench_context.py 的 ALWAYS_KEEP 口径）。
ROUND_DECISION_KEYWORDS: tuple[str, ...] = (
    "决定",
    "采用",
    "改成",
    "改为",
    "调整为",
    "定为",
    "待办",
    "未决",
    "下一步",
    "需要用户",
    "必须",
    "硬约束",
    "约束",
    "禁止",
    "不许",
    "不得",
    "只能",
    "限制",
)
#: 坑关键词（含英文，匹配时统一转小写）
#: 注意：base 里不放「回归」——中文「全量回归」指的是回归测试，不是坑
ROUND_PITFALL_KEYWORDS: tuple[str, ...] = (
    "因为",
    "根因",
    "报错",
    "失败",
    "原因",
    "踩坑",
    "坑",
    "regression",
    "crash",
)
#: 证据特征（命令 + 退出码 + 通过数 + 通过/失败标记；中英双语）
ROUND_EVIDENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bexit[\s:=]*(?:code[\s:=]*)?-?\d+", re.IGNORECASE),
    re.compile(r"(?:退出码|返回码|退出状态)\s*[:：]?\s*-?\d+"),
    re.compile(r"\b\d+\s+passed\b", re.IGNORECASE),
    re.compile(r"\b\d+\s+(?:tests?|用例|项)\s*(?:collected|收集)", re.IGNORECASE),
    re.compile(r"(?:collected|收集到)\s*\d+\s*(?:tests?|个用例|项)?", re.IGNORECASE),
    re.compile(r"\bok_rate\s*[:=]?\s*[\d.]+", re.IGNORECASE),
    re.compile(r"\btokens?\s*[:=]?\s*\d+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z])(?:PASS|FAIL|PASSED|FAILED)(?![A-Za-z])"),
)
#: 文件路径（带可选 `:行号` / `:起-止`）；扩展名白名单决定“改动”桶
ROUND_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.\\/-])"
    r"(?P<path>(?:[A-Za-z]:[\\/]|\.\.?[\\/]|/)?(?:[\w.@+-]+[\\/])*[\w.@+-]+\."
    r"(?:py|pyi|ts|tsx|js|jsx|mjs|md|json|jsonl|toml|cfg|ini|ya?ml|txt|ps1|bat|cmd"
    r"|sh|sql|html|htm|css|vue|rs|go|java|cpp))"
    r"(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?"
)
#: fact 的 kind 提示 → 桶（kind 明确时不看关键词）
ROUND_KIND_BUCKET: dict[str, str] = {
    "decision": "决策/未决",
    "open": "决策/未决",
    "param": "决策/未决",
    "constraint": "决策/未决",
    "lesson": "坑",
    "pitfall": "坑",
    "error": "坑",
    "evidence": "证据",
    "number": "证据",
    "path": "改动",
}


class _RoundPackInputError(ValueError):
    """round_pack 的输入问题（对外统一转成 ok=False，不抛给调用方）。"""


def _rp_sentences(value: Any) -> list[str]:
    """把一段文本切成句子（只按强分隔符切，**不按英文句点切**，避免切坏 `a.py:12`）。"""
    if value is None:
        return []
    raw = str(value).replace("\u3000", " ")
    parts = re.split(r"[。；;!！?？\n]+", raw)
    sentences: list[str] = []
    for part in parts:
        cleaned = re.sub(r"^[\s\-*•·›#>]+", "", part).strip()
        cleaned = _text(cleaned)
        if cleaned:
            sentences.append(cleaned)
    return sentences


def _rp_is_evidence(sentence: str) -> bool:
    return any(pattern.search(sentence) for pattern in ROUND_EVIDENCE_PATTERNS)


def _rp_path_tokens(sentence: str) -> list[str]:
    """抽 `path` / `path:line` / `path:起-止`（保持出现顺序，去重）。"""
    tokens: list[str] = []
    for match in ROUND_PATH_RE.finditer(sentence):
        path = str(match.group("path") or "")
        if not path:
            continue
        start = match.group("start")
        end = match.group("end")
        token = f"{path}:{start}" if start else path
        if start and end:
            token = f"{path}:{start}-{end}"
        if token not in tokens:
            tokens.append(token)
    return tokens


def _rp_rel_token(token: str, workspace: str) -> str:
    """workspace 内的绝对路径改写成相对路径（更短；不在 workspace 内原样保留）。"""
    if not workspace or not token:
        return token
    prefix = workspace.replace("\\", "/").rstrip("/")
    if not prefix:
        return token
    normalized = token.replace("\\", "/")
    if normalized.lower().startswith(prefix.lower() + "/"):
        return normalized[len(prefix) + 1 :]
    return token


def _rp_classify(sentence: str, kind_hint: str = "") -> str:
    """句子 → 桶名（空串表示不属任何桶）。kind 提示优先，其次按“决策 → 坑 → 证据 → 改动”。"""
    bucket = ROUND_KIND_BUCKET.get(str(kind_hint or "").strip().lower(), "")
    if bucket:
        return bucket
    # 句首显式桶名：写「决策：…」「坑：…」「证据：…」「改动：…」就必须进对应桶。
    # 第 41 轮实测：关键词表里有"决定"却没有"决策"，于是 `决策：不再用 playwright`
    # 被丢进兜底桶——**用户已经明说了类别，工具却不认**，这比猜错更糟。
    head = _text(sentence).lstrip()
    for prefix in ("决策", "决议", "未决", "改动", "证据", "坑", "陷阱", "教训", "结论"):
        if head.startswith(prefix):
            mapped = ROUND_HEAD_BUCKET.get(prefix, "")
            if mapped:
                return mapped
    lowered = sentence.lower()
    if any(keyword in lowered for keyword in ROUND_DECISION_KEYWORDS):
        return "决策/未决"
    if any(keyword in lowered for keyword in ROUND_PITFALL_KEYWORDS):
        return "坑"
    if _rp_is_evidence(sentence):
        return "证据"
    if _rp_path_tokens(sentence):
        return "改动"
    return ""


def _rp_scalar(value: Any) -> str:
    """dict fact 的值 → 文本（容器用确定性 json，保证同一输入同序）。"""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _rp_priority(value: Any) -> int:
    try:
        return max(0, min(3, int(value)))
    except (TypeError, ValueError):
        return 2


def _rp_one_dict(item: dict[Any, Any]) -> list[tuple[str, str, int]]:
    """单个 dict fact → [(文本, kind 提示, priority)]。"""
    kind = str(item.get("kind") or "")
    priority = _rp_priority(item.get("priority"))
    text = ""
    for field in ("text", "value", "line", "msg", "content", "detail"):
        candidate = _rp_scalar(item.get(field))
        if candidate.strip():
            text = candidate
            break
    if not text.strip():
        key = _rp_scalar(item.get("key"))
        value = _rp_scalar(item.get("value"))
        if key or value:
            text = f"{key}={value}" if key else value
    if not text.strip():
        # 普通映射：每个 key 一条（按 key 排序保证确定性；kind/priority 是元数据不算正文）
        entries: list[tuple[str, str, int]] = []
        for key in sorted((str(name) for name in item.keys())):
            if key in ("kind", "priority"):
                continue
            value = _rp_scalar(item.get(key))
            if value.strip():
                entries.append((f"{key}={value}", kind, priority))
        return entries
    return [(text, kind, priority)]


def _rp_one_item(item: Any) -> list[tuple[str, str, int]]:
    if item is None:
        return []
    if isinstance(item, str):
        return [(item, "", 2)] if item.strip() else []
    if isinstance(item, dict):
        return _rp_one_dict(item)
    if isinstance(item, bool):
        return [(str(item), "", 2)]
    if isinstance(item, (int, float)):
        return [(str(item), "", 2)]
    if isinstance(item, (list, tuple)):
        entries: list[tuple[str, str, int]] = []
        for sub in item:
            entries.extend(_rp_one_item(sub))
        return entries
    return []  # 其它对象：跳过（不抛）


def _rp_coerce_entries(facts: Any) -> list[tuple[str, str, int]]:
    """facts → [(文本, kind 提示, priority)]；类型不支持抛 _RoundPackInputError。"""
    if facts is None:
        return []
    if isinstance(facts, str):
        return [(facts, "", 2)] if facts.strip() else []
    if isinstance(facts, (list, tuple)):
        entries: list[tuple[str, str, int]] = []
        for item in facts:
            entries.extend(_rp_one_item(item))
        return entries
    if isinstance(facts, dict):
        for field in ("facts", "items", "lines", "entries", "round"):
            nested = facts.get(field)
            if isinstance(nested, (list, tuple)):
                return _rp_coerce_entries(list(nested))
        return _rp_one_dict(facts)
    raise _RoundPackInputError(
        f"facts 类型不支持：{type(facts).__name__}（支持 None / str / list[str] / list[dict] / dict）"
    )


def _rp_pick_goal(entries: Sequence[tuple[str, str, int]]) -> tuple[str, str]:
    """挑一句话当「本轮」目标：返回 `(裁剪后的目标行文本, 它来自的那句原文)`。

    同时返回来源句，是为了让调用方能判断"目标行是否已完整代表这句原文"——
    否则同一句会既出现在「本轮」、又完整出现在某个桶里，**同一内容占两份预算**
    （第 42 轮实测到的浪费；不丢数据，但违背"压缩省 token"的初衷）。
    """
    sentences: list[str] = []
    for text_value, _kind, _priority in entries:
        for sentence in _rp_sentences(text_value):
            if len(sentence) <= ROUND_GOAL_CLIP:
                return _clip(sentence, ROUND_GOAL_CLIP), sentence
            sentences.append(sentence)
    if not sentences:
        return "", ""
    longest = sentences[0]
    for sentence in sentences[1:]:
        if len(sentence) > len(longest):
            longest = sentence
    return _clip(longest, ROUND_GOAL_CLIP), longest


def _rp_round_line(round_value: int | None, goal: str) -> str:
    """「本轮」那一行：轮次 + 目标（都缺则为空串）。"""
    if round_value is None and not goal:
        return ""
    if round_value is None:
        return goal
    if not goal:
        return f"第 {round_value} 轮"
    return f"第 {round_value} 轮：{goal}"


def _rp_est_tokens(text: str) -> int:
    """token 估算：**必须**与 `dah.toolgroup.est_tokens` 完全一致（延迟 import 防循环）。"""
    try:
        from .toolgroup import est_tokens as _est

        return int(_est(text))
    except Exception:  # noqa: BLE001 - toolgroup 不可用时退回同口径实现
        if not text:
            return 0
        cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
        return round(cjk + (len(text) - cjk) / 3.6)


def _rp_budget(value: Any, default: int = ROUND_DEFAULT_BUDGET) -> int:
    """budget_chars 归一：非法值退回默认（不是压到 1，避免把包压没）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(ROUND_MAX_BUDGET, number))


def _rp_render(
    buckets: dict[str, list[dict[str, Any]]],
    *,
    round_line: str,
    round_alive: bool,
    dropped_counts: dict[str, int],
) -> str:
    """渲染：桶顺序固定；每桶先列保留行，再列 `…(裁掉 N 行)`；空桶不渲染。"""
    parts: list[str] = []
    for name in ROUND_BUCKETS:
        lines: list[str] = []
        if name == "本轮":
            if round_alive and round_line:
                lines.append(round_line)
        else:
            lines.extend(str(item.get("line") or "") for item in buckets.get(name, []))
        cut = int(dropped_counts.get(name, 0) or 0)
        if cut:
            lines.append(f"…(裁掉 {cut} 行)")
        lines = [line for line in lines if line]
        if not lines:
            continue
        body = "\n".join(f"- {line}" for line in lines)
        parts.append(f"## {name}\n{body}")
    return "\n".join(parts)


def _rp_write_ledger(
    entries: Sequence[tuple[str, str, int]],
    *,
    workspace: str = "",
    round_value: int | None = None,
) -> None:
    """把本轮 facts 追加进账本（复用 `dah.context.ledger.Ledger` 的 JSONL 追加路径）。"""
    if not entries:
        return
    from .context.ledger import Ledger
    from .schemas import FACT_KINDS

    ledger = Ledger(ROUND_LEDGER)
    for text_value, kind_hint, priority in entries:
        kind = str(kind_hint or "").strip().lower()
        if kind not in FACT_KINDS:
            kind = "fact"
        ledger.add(
            kind,
            str(text_value),
            key=workspace,
            turn=int(round_value or 0),
            priority=priority,
            source="round_pack",
        )


def round_pack(
    facts: Any = None,
    *,
    workspace: str = "",
    round_no: int | None = None,
    budget_chars: int = ROUND_DEFAULT_BUDGET,
    budget_tokens: int | None = None,
) -> dict[str, Any]:
    """把**本轮**上下文压成一块可粘贴的紧凑文本（分桶、顺序固定、确定性）。

    - `facts`：list[str] / list[dict]（可含 text/value/kind/priority）/ dict，也接受单条 str；
      桶内保留顺序按 `priority` 升序——**0 最要紧、3 最不重要**（与 `dah/context/packer.py` 同口径），
      预算紧张时先丢数字大的；
    - `workspace`：给了就把该工作区内的绝对路径在「改动」桶里改写成相对路径（更短）；
    - `round_no`：给了就写进「本轮」行（`第 N 轮：目标`）；目标句若本身属于某个语义桶
      （决策/证据/坑/改动），就去那个桶，「本轮」不重复渲染同一行；
    - `budget_chars`：块总长上限（超出按 决策/未决 > 坑 > 证据 > 改动 > 本轮 裁）；
    - `budget_tokens`：给了则 `budget_chars = budget_tokens * 2`，并额外保证 `est_tokens ≤ budget_tokens`。

    返回 `{"ok","pack","chars","est_tokens","buckets","dropped"}`；输入问题返回
    `{"ok": False, "error": "<中文原因>"}`，不抛异常。同一输入两次调用 `pack` 逐字符相同
    （无时间戳、无随机、无 set 迭代）。facts 同时追加进本轮账本（`ROUND_LEDGER`）。
    """
    try:
        return _rp_impl(
            facts,
            workspace=workspace,
            round_no=round_no,
            budget_chars=budget_chars,
            budget_tokens=budget_tokens,
        )
    except _RoundPackInputError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 契约：报错降级成 ok=False，不 raise
        _log(f"round_pack 失败: {type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"压缩本轮上下文失败：{type(exc).__name__}: {exc}"}


def _rp_impl(
    facts: Any,
    *,
    workspace: str,
    round_no: Any,
    budget_chars: Any,
    budget_tokens: Any,
) -> dict[str, Any]:
    try:
        workspace_text = _text(workspace) if workspace is not None else ""
    except Exception:  # noqa: BLE001 - 奇怪对象当没给
        workspace_text = ""

    round_value: int | None
    if round_no is None:
        round_value = None
    else:
        try:
            round_value = int(round_no)
        except (TypeError, ValueError):
            round_value = None

    # token 约束优先：给了 budget_tokens 就以它换算字符预算
    token_cap: int | None = None
    if budget_tokens is not None:
        try:
            token_cap = max(1, int(budget_tokens))
        except (TypeError, ValueError):
            token_cap = None
    budget = _rp_budget(budget_chars if token_cap is None else token_cap * 2)

    entries = _rp_coerce_entries(facts)
    goal, goal_source = _rp_pick_goal(entries)
    # 目标句是否被「本轮」行**完整**代表：只有原文不超裁剪上限时才算完整。
    # 若原文更长，就干脆不把目标塞进「本轮」行（那行只留「第 N 轮」），
    # 让这句原文以完整形态只出现在一个桶里——避免"头 + 全文"各占一份预算。
    goal_fully_rendered = bool(goal) and bool(goal_source) and len(goal_source) <= ROUND_GOAL_CLIP
    if goal and not goal_fully_rendered:
        goal = ""
    if goal and _rp_classify(goal):
        # 目标句本身是决策/证据/坑/改动 → 去它的语义桶（同一行只留一次，「本轮」不重复渲染）
        goal = ""
        goal_fully_rendered = False
    round_line = _rp_round_line(round_value, goal)
    round_alive = bool(round_line)

    buckets: dict[str, list[dict[str, Any]]] = {name: [] for name in ROUND_BUCKETS}
    # 行级去重（dict 保插入序 → 确定性）；「本轮」已渲染的目标句不再进别的桶
    seen: dict[str, int] = {}
    if goal:
        seen[goal] = 0
    # 已被「本轮」行完整代表的那句原文也标记为已消费，桶里跳过它（防重复占预算）
    consumed_goal_source: set[str] = set()
    if goal and goal_fully_rendered and goal_source:
        consumed_goal_source.add(goal_source)
    for text_value, kind_hint, priority in entries:
        for sentence in _rp_sentences(text_value):
            if sentence in consumed_goal_source:
                continue  # 已由「本轮」行完整代表，别再进桶（避免同内容占两份预算）
            bucket = _rp_classify(sentence, kind_hint)
            if not bucket:
                # **认不出桶 ≠ 不重要**：旧实现直接 continue（静默丢弃），
                # 于是 12 条叙述事实只留下 1 条、dropped 还是 0（第 41 轮实测）。
                # 现在收进兜底桶「其它」：先保住信息，真被预算裁掉时也照实报数。
                bucket = "其它"
            if bucket == "改动":
                for token in _rp_path_tokens(sentence):
                    line = _rp_rel_token(token, workspace_text)
                    if not line or line in seen:
                        continue
                    seen[line] = 0
                    buckets["改动"].append({"line": line, "priority": priority})
                continue
            line = _clip(sentence, ROUND_LINE_CLIP)
            if not line or line in seen:
                continue
            seen[line] = 0
            buckets[bucket].append({"line": line, "priority": priority})
    # 桶内按 priority 升序（0 最要紧 → 3 最不重要，与 dah/context/packer.py 同一口径）；
    # 稳定排序：同优先级保持原顺序。裁剪时 pop 队尾 = 先丢最不重要的。
    for name in ("改动", "证据", "决策/未决", "坑"):
        items = buckets[name]
        if len(items) > 1:
            buckets[name] = sorted(items, key=lambda item: int(item.get("priority", 2)))

    dropped_counts: dict[str, int] = {name: 0 for name in ROUND_BUCKETS}
    pack = _rp_render(
        buckets,
        round_line=round_line,
        round_alive=round_alive,
        dropped_counts=dropped_counts,
    )
    total = sum(len(items) for items in buckets.values()) + (1 if round_alive else 0)

    def _over(text: str) -> bool:
        if len(text) > budget:
            return True
        return token_cap is not None and _rp_est_tokens(text) > token_cap

    while total > 0 and _over(pack):
        progressed = False
        for name in ROUND_DROP_ORDER:
            if name == "本轮":
                if round_alive:
                    round_alive = False
                    dropped_counts["本轮"] += 1
                    total -= 1
                    progressed = True
                    break
            elif buckets[name]:
                buckets[name].pop()
                dropped_counts[name] += 1
                total -= 1
                progressed = True
                break
        if not progressed:
            break
        pack = _rp_render(
            buckets,
            round_line=round_line,
            round_alive=round_alive,
            dropped_counts=dropped_counts,
        )
    if len(pack) > budget:
        # 极端预算：所有桶都裁光了还超 → 硬截断（保证 ≤ budget_chars 的硬承诺）
        pack = pack[:budget].rstrip()

    # 账本：失败不影响压缩块（记 stderr，ok 仍为 True）
    try:
        _rp_write_ledger(entries, workspace=workspace_text, round_value=round_value)
    except Exception as exc:  # noqa: BLE001
        _log(f"round_pack 写账本失败: {type(exc).__name__}: {exc}")

    return {
        "ok": True,
        "pack": pack,
        "chars": len(pack),
        "est_tokens": _rp_est_tokens(pack),
        "buckets": {
            "本轮": 1 if (round_alive and round_line) else 0,
            "改动": len(buckets["改动"]),
            "证据": len(buckets["证据"]),
            "决策/未决": len(buckets["决策/未决"]),
            "坑": len(buckets["坑"]),
            "其它": len(buckets["其它"]),
        },
        "dropped": sum(dropped_counts.values()),
    }
