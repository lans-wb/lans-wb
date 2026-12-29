"""大项目持久状态机：``.dah/state.json`` 断点续传 + spec/plan/文件漂移检测。

设计（对应“大项目交付 4 个硬问题”之 1）：
- 每次状态变更立即原子落盘（``temp + os.replace``），进程崩溃后 ``load()`` 即可恢复；
- 里程碑按 ``seq`` upsert（重复记录不会产生重复状态），``history`` 硬上限 200 条；
- ``check_drift`` 对比 spec 文本哈希、plan_id、文件内容哈希基线，给出 next_action；
- ``.dah/state.json`` 损坏时自动备份为 ``state.bad*.json`` 并重建，不抛异常；
- 项目 key 用 workspace 绝对路径稳定哈希（同一工作区永远同 key）。

公开 API（Lead 接线用）：
    ProjectStateStore(workspace, *, project_key="")
        .load() -> ProjectState
        .save(state=None) -> ProjectState
        .transition(to_phase, *, status=None, next_action="", detail=None) -> ProjectState
        .record_milestone(seq, status="passed", *, kind="milestone", ...) -> ProjectState
        .record_gate(gate: dict | GateSummary) -> ProjectState
        .history(limit=200) -> list[dict]
        .resume_plan() -> dict
        .bind_spec(spec_text) / .bind_contract(contract_hash) / .bind_plan(plan)
        .snapshot_files(files=None) -> dict
        .check_drift(spec_text=None, plan=None) -> dict
        .describe() -> dict
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import util
from ..schemas import Plan, ProjectState, TaskCard
from . import _files

#: history 硬上限（防止无限增长）。
HISTORY_LIMIT = 200

#: 合法状态迁移（``failed`` 允许从失败点重试任意后续阶段）。
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "init": frozenset({"init", "contract", "failed"}),
    "contract": frozenset({"contract", "plan", "failed"}),
    "plan": frozenset({"plan", "execute", "failed"}),
    "execute": frozenset({"execute", "gate", "failed"}),
    "gate": frozenset({"gate", "execute", "repair", "cleanroom", "done", "failed"}),
    "repair": frozenset({"repair", "execute", "gate", "failed"}),
    "cleanroom": frozenset({"cleanroom", "done", "failed"}),
    "done": frozenset({"done"}),
    "failed": frozenset({"init", "contract", "plan", "execute", "repair", "gate", "cleanroom", "failed"}),
}

#: 阶段 -> 默认状态。
_STATUS_BY_PHASE: dict[str, str] = {"done": "success", "failed": "failed"}


class ProjectStateStore:
    """项目状态持久化（单文件状态 + 文件哈希基线，全部原子写）。"""

    def __init__(self, workspace: str | Path, *, project_key: str = "") -> None:
        self.workspace = Path(workspace).resolve()
        self.dah_dir = self.workspace / ".dah"
        self.state_path = self.dah_dir / "state.json"
        self.files_path = self.dah_dir / "state_files.json"
        self.project_key = str(project_key or "").strip() or _files.stable_project_key(self.workspace)
        self._cached: ProjectState | None = None

    # ------------------------------------------------------------------
    # 读 / 写
    # ------------------------------------------------------------------
    def load(self) -> ProjectState:
        """读取状态；文件缺失返回全新状态，损坏自动备份并重建（不抛异常）。"""

        if not self.state_path.is_file():
            state = self._new_state()
            self._persist(state)
            return state
        raw: Any = None
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return self._recover(f"state.json 无法解析: {type(exc).__name__}: {exc}")
        if not isinstance(raw, dict):
            return self._recover(f"state.json 顶层不是对象（实际 {type(raw).__name__}）")
        try:
            state = ProjectState.from_dict(raw)
        except (TypeError, ValueError) as exc:  # pragma: no cover - from_dict 很宽松
            return self._recover(f"state.json 字段非法: {type(exc).__name__}: {exc}")
        state.project_key = state.project_key or self.project_key
        state.workspace = str(self.workspace)
        if not isinstance(state.milestones, list):
            state.milestones = []
        if not isinstance(state.history, list):
            state.history = []
        self._trim_history(state)
        self._cached = state
        return state

    def save(self, state: ProjectState | None = None) -> ProjectState:
        """原子保存状态（自动刷新 updated_at 并裁剪 history）。"""

        target = state if state is not None else (self._cached or self.load())
        self._touch(target)
        self._persist(target)
        return target

    def _new_state(self) -> ProjectState:
        state = ProjectState(project_key=self.project_key, workspace=str(self.workspace))
        self._append_history(state, {"kind": "create", "phase": state.phase})
        return state

    def _recover(self, reason: str) -> ProjectState:
        """损坏恢复：备份坏文件 -> 重建状态 -> 记 recover 事件。"""

        backup = self._backup_path()
        raw_text = ""
        try:
            raw_text = self.state_path.read_text(encoding="utf-8", errors="replace")
        except OSError:  # pragma: no cover
            raw_text = ""
        try:
            util.write_text(backup, raw_text or "(empty)")
        except OSError:  # pragma: no cover
            backup = Path("")
        state = self._new_state()
        self._append_history(
            state,
            {
                "kind": "recover",
                "reason": reason,
                "backup": _files.rel_to(backup, self.workspace) if str(backup) else "",
            },
        )
        self._touch(state)
        self._persist(state)
        self._cached = state
        return state

    def _backup_path(self) -> Path:
        """坏文件备份路径：``state.bad.json``，已存在则 ``state.bad.N.json``。"""

        base = self.dah_dir / "state.bad.json"
        if not base.exists():
            return base
        for index in range(2, 1000):
            candidate = self.dah_dir / f"state.bad.{index}.json"
            if not candidate.exists():
                return candidate
        return self.dah_dir / "state.bad.json"

    def _persist(self, state: ProjectState) -> None:
        self.dah_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
        util.write_text(self.state_path, payload)
        self._cached = state

    # ------------------------------------------------------------------
    # 状态迁移
    # ------------------------------------------------------------------
    def transition(
        self,
        to_phase: str,
        *,
        status: str | None = None,
        next_action: str = "",
        detail: str | None = None,
    ) -> ProjectState:
        """状态迁移（重复迁移=幂等 noop；非法迁移抛 ValueError 且不落盘）。"""

        phase = str(to_phase or "").strip().lower()
        if phase not in ALLOWED_TRANSITIONS:
            raise ValueError(f"未知阶段: {to_phase!r}（支持: {', '.join(sorted(ALLOWED_TRANSITIONS))}）")
        state = self.load()
        current = str(state.phase or "init")
        if phase == current:
            if next_action:
                state.next_action = next_action
            self._append_history(state, {"kind": "noop", "phase": phase, "detail": detail or ""})
            return self.save(state)
        allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
        if phase not in allowed:
            raise ValueError(
                f"非法状态迁移: {current} -> {phase}（允许: {', '.join(sorted(allowed)) or '无'}）"
            )
        state.phase = phase
        state.status = str(status or _STATUS_BY_PHASE.get(phase, "running"))
        if next_action:
            state.next_action = next_action
        elif phase == "done":
            state.next_action = "项目已完成：可运行 cleanroom 终验并交付"
        elif phase == "failed":
            state.next_action = "查看 .dah 门禁报告定位失败项后重试（可 dah project run --resume）"
        self._append_history(
            state,
            {"kind": "transition", "from": current, "to": phase, "detail": detail or ""},
        )
        return self.save(state)

    def record_milestone(
        self,
        seq: int,
        status: str = "passed",
        *,
        kind: str = "milestone",
        detail: str = "",
        failed_checks: Iterable[str] | None = None,
        attribution_category: str = "",
        report_path: str = "",
    ) -> ProjectState:
        """记录/更新某个里程碑（同 seq upsert，不产生重复条目）。"""

        state = self.load()
        self._upsert_milestone(
            state,
            seq=seq,
            status=status,
            kind=kind,
            detail=detail,
            failed_checks=list(failed_checks or []),
            attribution_category=attribution_category,
            report_path=report_path,
        )
        state.attempts = int(state.attempts) + 1
        state.phase = "gate" if status == "passed" else ("failed" if kind == "cleanroom" else "repair")
        if state.phase == "failed":
            state.status = "failed"
        state.next_action = self._next_action(state)
        return self.save(state)

    def record_gate(self, gate: Any) -> ProjectState:
        """记录一次门禁报告（dict 或 GateSummary）；自动推进/回退阶段。"""

        payload = gate.to_dict() if hasattr(gate, "to_dict") else dict(gate or {})
        kind = str(payload.get("kind") or "milestone")
        status = str(payload.get("status") or "unknown")
        seq_raw = payload.get("milestone_seq")
        state = self.load()
        if kind == "milestone" and seq_raw is not None:
            try:
                seq = int(seq_raw)
            except (TypeError, ValueError):
                seq = None
            if seq is not None:
                self._upsert_milestone(
                    state,
                    seq=seq,
                    status=status,
                    kind=kind,
                    detail=str(payload.get("detail") or ""),
                    failed_checks=[str(item) for item in (payload.get("failed_checks") or [])],
                    attribution_category=str(payload.get("attribution_category") or ""),
                    report_path=str(payload.get("report_path") or ""),
                )
        state.attempts = int(state.attempts) + 1
        if status == "passed":
            state.phase = "cleanroom" if kind == "cleanroom" else "gate"
        elif kind == "cleanroom":
            state.phase = "failed"
            state.status = "failed"
        else:
            state.phase = "repair"
        self._append_history(
            state,
            {
                "kind": "gate",
                "gate_kind": kind,
                "milestone_seq": payload.get("milestone_seq"),
                "status": status,
                "failed_checks": [str(item) for item in (payload.get("failed_checks") or [])][:10],
            },
        )
        state.next_action = self._next_action(state)
        return self.save(state)

    def _upsert_milestone(
        self,
        state: ProjectState,
        *,
        seq: int,
        status: str,
        kind: str,
        detail: str,
        failed_checks: list[str],
        attribution_category: str,
        report_path: str,
    ) -> None:
        try:
            number = int(seq)
        except (TypeError, ValueError):
            number = 0
        now = util.now_iso()
        entry: dict[str, Any] = {
            "seq": number,
            "status": str(status or "unknown"),
            "kind": str(kind or "milestone"),
            "detail": str(detail or "")[:2000],
            "failed_checks": list(failed_checks)[:20],
            "attribution_category": str(attribution_category or ""),
            "report_path": str(report_path or ""),
            "updated_at": now,
        }
        milestones = state.milestones if isinstance(state.milestones, list) else []
        replaced = False
        for index, item in enumerate(milestones):
            if not isinstance(item, dict):
                continue
            try:
                same = int(item.get("seq") or 0) == number
            except (TypeError, ValueError):
                same = False
            if same:
                entry["created_at"] = item.get("created_at") or now
                milestones[index] = entry
                replaced = True
                break
        if not replaced:
            entry["created_at"] = now
            milestones.append(entry)
        milestones.sort(key=lambda item: int(item.get("seq") or 0) if isinstance(item, dict) else 0)
        state.milestones = milestones
        self._append_history(
            state,
            {"kind": "milestone", "seq": number, "status": str(status), "detail": str(detail or "")[:300]},
        )

    # ------------------------------------------------------------------
    # 历史
    # ------------------------------------------------------------------
    def history(self, limit: int = 200) -> list[dict]:
        """返回最近 ``limit`` 条历史（默认 200；存储硬上限 200）。"""

        state = self.load()
        items = [item for item in state.history if isinstance(item, dict)]
        count = max(1, min(int(limit or HISTORY_LIMIT), HISTORY_LIMIT))
        return [dict(item) for item in items[-count:]]

    def _append_history(self, state: ProjectState, event: dict[str, Any]) -> None:
        history = state.history if isinstance(state.history, list) else []
        entry = {"at": event.get("at") or util.now_iso()}
        entry.update({key: value for key, value in event.items() if key != "at"})
        history.append(entry)
        state.history = history
        self._trim_history(state)

    @staticmethod
    def _trim_history(state: ProjectState) -> None:
        if isinstance(state.history, list) and len(state.history) > HISTORY_LIMIT:
            state.history = state.history[-HISTORY_LIMIT:]

    # ------------------------------------------------------------------
    # 基线 / 漂移
    # ------------------------------------------------------------------
    def bind_spec(self, spec_text: str) -> ProjectState:
        """记录 spec 文本哈希（漂移检测基线之一）。"""

        state = self.load()
        state.spec_hash = _files.sha256_text(spec_text or "")
        self._append_history(state, {"kind": "bind_spec", "spec_hash": state.spec_hash})
        return self.save(state)

    def bind_contract(self, contract_hash: str) -> ProjectState:
        """记录契约哈希（由 guard/contract 层提供）。"""

        state = self.load()
        state.contract_hash = str(contract_hash or "")
        self._append_history(state, {"kind": "bind_contract", "contract_hash": state.contract_hash})
        return self.save(state)

    def bind_plan(self, plan: Plan | dict[str, Any]) -> ProjectState:
        """记录 plan_id 与计划文件集合（漂移检测基线之二）。"""

        state = self.load()
        payload = plan.to_dict() if hasattr(plan, "to_dict") else dict(plan or {})
        state.plan_id = str(payload.get("plan_id") or "")
        files: list[str] = []
        for task in payload.get("tasks") or []:
            if isinstance(task, dict):
                for path in task.get("files") or []:
                    normalized = _files.normalize_rel(str(path))
                    if normalized and normalized not in files:
                        files.append(normalized)
        files.sort()
        state.files = files
        if state.phase in ("init", "contract"):
            state.phase = "plan"
            state.status = "running"
        self._append_history(state, {"kind": "bind_plan", "plan_id": state.plan_id, "files": len(files)})
        return self.save(state)

    def snapshot_files(self, files: Iterable[str] | None = None) -> dict[str, str]:
        """建立文件内容哈希基线（``.dah/state_files.json``，原子写）。"""

        if files is None:
            hashes = _files.hash_files(self.workspace)
        else:
            hashes = _files.hash_files(self.workspace, files)
        payload = {"files": hashes, "count": len(hashes), "ts": util.now_iso()}
        util.write_text(self.files_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        state = self.load()
        state.files = sorted(hashes)
        self._append_history(state, {"kind": "snapshot_files", "count": len(hashes)})
        self.save(state)
        return hashes

    def _load_baseline(self) -> dict[str, str]:
        payload = _files.read_json_safe(self.files_path, {}) or {}
        files = payload.get("files") if isinstance(payload, dict) else {}
        if not isinstance(files, dict):
            return {}
        return {str(key): str(value) for key, value in files.items() if str(key).strip()}

    def check_drift(
        self,
        spec_text: str | None = None,
        plan: Plan | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """检测 spec 哈希 / plan_id / 文件内容哈希是否漂移，返回结构化结论与 next_action。"""

        state = self.load()
        spec_changed = False
        if spec_text is not None:
            current_hash = _files.sha256_text(spec_text)
            spec_changed = bool(state.spec_hash) and current_hash != state.spec_hash
        plan_changed = False
        plan_id = ""
        if plan is not None:
            payload = plan.to_dict() if hasattr(plan, "to_dict") else dict(plan or {})
            plan_id = str(payload.get("plan_id") or "")
            plan_changed = bool(state.plan_id) and bool(plan_id) and plan_id != state.plan_id
        baseline = self._load_baseline()
        current = _files.hash_files(self.workspace)
        has_baseline = bool(baseline)
        added: list[str] = []
        removed: list[str] = []
        modified: list[str] = []
        if has_baseline:
            added = sorted(set(current) - set(baseline))
            removed = sorted(set(baseline) - set(current))
            modified = sorted(path for path in set(current) & set(baseline) if current[path] != baseline[path])
        files_changed = bool(added or removed or modified)
        drifted = bool(spec_changed or plan_changed or files_changed)

        actions: list[str] = []
        if spec_changed:
            actions.append("SPEC 已变更：重新冻结契约并重跑计划（dah project contract && dah plan）")
        if plan_changed:
            actions.append("计划已变更：按新 plan 重生成任务并重跑受影响里程碑（dah project plan）")
        if files_changed:
            actions.append("工作区文件已变更：先跑影响面分析，再重跑受影响里程碑门禁（dah impact / dah project gate）")
        if not has_baseline:
            actions.append("尚未建立文件哈希基线：先 bind_plan + snapshot_files 再持续检测漂移")
        next_action = actions[0] if actions else "无漂移：继续执行下一里程碑"
        if drifted:
            state.next_action = next_action
            self._append_history(
                state,
                {
                    "kind": "drift",
                    "spec_changed": spec_changed,
                    "plan_changed": plan_changed,
                    "files_changed": files_changed,
                    "added": len(added),
                    "modified": len(modified),
                    "removed": len(removed),
                },
            )
            self.save(state)
        detail = (
            f"spec_changed={spec_changed} plan_changed={plan_changed} "
            f"files: +{len(added)} ~{len(modified)} -{len(removed)}"
            if has_baseline
            else f"spec_changed={spec_changed} plan_changed={plan_changed} files=无基线"
        )
        return {
            "drifted": drifted,
            "spec_changed": spec_changed,
            "plan_changed": plan_changed,
            "files_changed": files_changed,
            "files": {
                "added": added,
                "modified": modified,
                "removed": removed,
                "baseline_count": len(baseline),
                "current_count": len(current),
            },
            "has_baseline": has_baseline,
            "spec_hash": state.spec_hash,
            "plan_id": state.plan_id,
            "phase": state.phase,
            "status": state.status,
            "next_action": next_action,
            "detail": detail,
        }

    # ------------------------------------------------------------------
    # 断点续传 / 摘要
    # ------------------------------------------------------------------
    def resume_plan(self) -> dict[str, Any]:
        """断点续传计划：已完成/失败/待执行里程碑 + 下一步动作。"""

        state = self.load()
        milestones = [item for item in state.milestones if isinstance(item, dict)]
        numbered: list[tuple[int, dict[str, Any]]] = []
        for item in milestones:
            try:
                numbered.append((int(item.get("seq") or 0), item))
            except (TypeError, ValueError):
                continue
        numbered.sort(key=lambda pair: pair[0])
        total = len(numbered)
        completed = [seq for seq, item in numbered if str(item.get("status")) == "passed"]
        failed = [seq for seq, item in numbered if str(item.get("status")) in ("failed", "blocked")]
        pending = [seq for seq, item in numbered if str(item.get("status")) not in ("passed", "failed", "blocked")]
        phase = str(state.phase or "init")
        status = str(state.status or "pending")
        spec_hash = state.spec_hash
        plan_id = state.plan_id
        attempts = int(state.attempts or 0)

        if status == "success" or phase == "done":
            resume_from = total + 1
            next_action = "项目已完成：可运行 cleanroom 终验并交付"
        elif failed:
            resume_from = failed[0]
            next_action = (
                f"修复并重跑 L{failed[0]} 门禁：dah project gate --workspace {self.workspace} --milestone {failed[0]}"
            )
        elif not plan_id or phase in ("init", "contract"):
            resume_from = 0
            next_action = "先完成契约冻结与计划（dah project contract / dah project plan）"
        elif completed:
            resume_from = max(completed) + 1
            next_action = f"从 L{resume_from} 继续执行（dah project run --resume --workspace {self.workspace}）"
        else:
            resume_from = 1
            next_action = "从 L1 开始执行（dah project run --workspace ...）"
        return {
            "project_key": state.project_key,
            "workspace": str(self.workspace),
            "phase": phase,
            "status": status,
            "spec_hash": spec_hash,
            "plan_id": plan_id,
            "attempts": attempts,
            "total_milestones": total,
            "completed_milestones": completed,
            "failed_milestones": failed,
            "pending_milestones": pending,
            "resume_from": resume_from,
            "next_action": next_action,
        }

    def describe(self) -> dict[str, Any]:
        """人类可读状态摘要（CLI ``dah state`` / MCP 工具用）。"""

        state = self.load()
        resume = self.resume_plan()
        milestones = [item for item in state.milestones if isinstance(item, dict)]
        passed = [item for item in milestones if str(item.get("status")) == "passed"]
        failed = [item for item in milestones if str(item.get("status")) in ("failed", "blocked")]
        baseline = self._load_baseline()
        summary = (
            f"项目 {state.project_key or self.project_key}：阶段 {state.phase} / 状态 {state.status}；"
            f"里程碑 {len(passed)}/{len(milestones)} 通过；尝试 {state.attempts} 次；"
            f"下一步：{state.next_action or resume['next_action']}"
        )
        return {
            "project_key": state.project_key or self.project_key,
            "workspace": str(self.workspace),
            "phase": state.phase,
            "status": state.status,
            "spec_hash": state.spec_hash,
            "contract_hash": state.contract_hash,
            "plan_id": state.plan_id,
            "attempts": int(state.attempts or 0),
            "files": list(state.files),
            "milestones": {
                "total": len(milestones),
                "passed": len(passed),
                "failed": len(failed),
                "pending": len(milestones) - len(passed) - len(failed),
                "last_passed_seq": max((int(item.get("seq") or 0) for item in passed), default=0),
            },
            "baseline_files": len(baseline),
            "history_entries": len(state.history),
            "resume": resume,
            "next_action": state.next_action or resume["next_action"],
            "updated_at": state.updated_at,
            "ts": state.ts,
            "summary": summary,
        }

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _next_action(self, state: ProjectState) -> str:
        """根据当前里程碑状态给出下一步动作文本。"""

        milestones = [item for item in state.milestones if isinstance(item, dict)]
        failed = [
            item
            for item in milestones
            if str(item.get("status")) in ("failed", "blocked")
        ]
        if failed:
            seq = failed[0].get("seq")
            return f"修复并重跑 L{seq} 门禁（dah project gate --milestone {seq}）"
        if state.phase == "failed":
            return "查看 .dah 门禁报告定位失败项后重试"
        if state.phase == "done":
            return "项目已完成：可运行 cleanroom 终验并交付"
        if not state.plan_id:
            return "先完成契约冻结与计划（dah project contract / dah project plan）"
        return "继续执行下一里程碑（dah project run --resume）"

    @staticmethod
    def _touch(state: ProjectState) -> None:
        state.updated_at = util.now_iso()
        if not state.ts:
            state.ts = state.updated_at
        state.project_key = state.project_key or ""


__all__ = [
    "ProjectStateStore",
    "HISTORY_LIMIT",
    "ALLOWED_TRANSITIONS",
    "load_plan_snapshot",
    "plan_from_mapping",
    "task_from_mapping",
]


# ---------------------------------------------------------------------------
# plan.json 反序列化（断点续传用：schemas.Plan/ TaskCard 的 from_dict 不递归子对象）
# ---------------------------------------------------------------------------
def task_from_mapping(payload: dict[str, Any]) -> TaskCard:
    """把 plan.json 里的任务 dict 还原成 ``TaskCard``（含 files/depends_on/detail）。"""

    task = TaskCard.from_dict(payload) if isinstance(payload, dict) else TaskCard()
    if isinstance(payload, dict):
        task.files = [str(path) for path in (payload.get("files") or [])]
        task.depends_on = [str(item) for item in (payload.get("depends_on") or [])]
        task.acceptance = [str(item) for item in (payload.get("acceptance") or [])]
        task.detail = payload.get("detail") if isinstance(payload.get("detail"), dict) else {}
    return task


def plan_from_mapping(payload: Any) -> Plan | None:
    """把 plan.json 反序列化为 ``Plan``（tasks 正确还原为 TaskCard，供 resume 使用）。"""

    if not isinstance(payload, dict):
        return None
    try:
        plan = Plan.from_dict(payload)
    except (TypeError, ValueError):
        return None
    plan.tasks = [task_from_mapping(item) for item in (payload.get("tasks") or []) if isinstance(item, dict)]
    layers = payload.get("layers") or []
    plan.layers = [
        [str(task_id) for task_id in layer] for layer in layers if isinstance(layer, list)
    ]
    plan.warnings = [str(item) for item in (payload.get("warnings") or [])]
    return plan


def load_plan_snapshot(workspace: str | Path) -> Plan | None:
    """读取 ``<workspace>/.dah/plan.json`` 并还原成可执行的 ``Plan``（缺失/损坏返回 None）。

    project.py 的 ``run --resume`` 用它替代 ``Plan.from_dict(plan.json)``，避免
    tasks 仍是 dict 导致 ``task.task_id`` AttributeError（断点续传必需）。
    """

    root = Path(workspace).resolve()
    payload = util.read_json(root / ".dah" / "plan.json", None)
    return plan_from_mapping(payload)
