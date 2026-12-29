"""经验层：L0 轨迹 / L1 反思 / L2 跨任务规律 + 治理 + 检索（OWNED BY teammate: knowledge）。

接口：
    class ExperienceStore:
        def __init__(self, db_path: str | Path | None = None)
        def record_trajectory(self, traj: Trajectory) -> str
        def trajectories(self, *, limit=20) -> list[dict]
        def reflect(self, traj: Trajectory) -> list[ExperienceEntry]      # L1：单任务反思
        def promote(self) -> list[ExperienceEntry]                        # L2：>=2 条同型 L1 归纳规律
        def add(self, entry: ExperienceEntry) -> str
        def search(self, query: str, *, task_type="", limit=5) -> list[ExperienceEntry]
        def governance(self) -> dict     # 使用/成功统计、淘汰低价值、标记 deprecated
        def stats(self) -> dict
        def close(self) -> None

    search_codebank(query: str, limit: int = 2) -> list[dict]
        # 复用用户已有 <slm2-root>\\data\\codebank（BM25+CJK bigram）；不可用返回 []

要求：
- L0 轨迹 SQLite 落盘；L1 从失败归因/门禁结果确定性提炼（禁止编造教训）；
- 经验条目结构遵循 schemas.ExperienceEntry；
- 检索按任务类型 + 环境标签 + 文本相关度排序；被标记 deprecated 的不返回；
- governance：usage<2 且 fail>=success 的条目标 deprecated；输出审计统计；
- 单测覆盖：record→reflect→search→governance 全链路 + codebank 降级。

确定性约定：
- 轨迹/经验落盘自增行 id，读回按行 id 排序（最新在前），不依赖时间字符串比较；
- L1/L2 条目的 exp_id 由内容哈希派生，重复 reflect/promote 幂等（不会重复膨胀）；
- 经验内容全部来自轨迹结构化字段（门禁状态/归因类别/阶段），不引入外部事实。
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from . import paths
from .diagnose import CATEGORY_CN, diagnose_gate, repair_actions
from .schemas import ExperienceEntry, Trajectory
from .util import clip, json_dumps, normalize_space, short_id, stable_hash

__all__ = ["ExperienceStore", "search_codebank"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trajectories (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    traj_id TEXT NOT NULL UNIQUE,
    task_type TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    project_key TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT 'unknown',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ts TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS experiences (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    exp_id TEXT NOT NULL UNIQUE,
    level TEXT NOT NULL DEFAULT 'L1',
    task_type TEXT NOT NULL DEFAULT '',
    env_tags TEXT NOT NULL DEFAULT '[]',
    strategy TEXT NOT NULL DEFAULT '',
    conditions TEXT NOT NULL DEFAULT '',
    failure_prevention TEXT NOT NULL DEFAULT '',
    source_trajectory_ids TEXT NOT NULL DEFAULT '[]',
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    ts TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_exp_level_status ON experiences(level, status);
CREATE INDEX IF NOT EXISTS idx_exp_task_type ON experiences(task_type);
CREATE INDEX IF NOT EXISTS idx_traj_task_type ON trajectories(task_type);
"""

#: 视为“门禁通过”的状态值。
_PASS_STATUSES = ("passed", "ok", "success", "done", "已通过")
_FAIL_PHASE_STATUSES = ("failed", "error", "blocked", "timeout")

_ASCII_WORD = re.compile(r"[a-z0-9_]{2,}")


def _json_list(raw: Any) -> list[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


def _deterministic_id(prefix: str, *parts: Any) -> str:
    return f"exp_{stable_hash(prefix, *parts, length=10)}"


def _gate_passed(report: dict[str, Any]) -> bool:
    status = str(report.get("status") or "").lower()
    ok = report.get("ok")
    return ok is True or status in _PASS_STATUSES


def _gate_ref(report: dict[str, Any]) -> str:
    kind = str(report.get("kind") or "milestone")
    seq = report.get("milestone_seq")
    return f"{kind}:{seq}" if seq not in (None, "") else kind


def _tokens(text: str) -> list[str]:
    """确定性分词：ASCII 词 + CJK bigram（保留单字），用于轻量相关度排序。"""

    lowered = (text or "").lower()
    tokens = list(_ASCII_WORD.findall(lowered))
    cjk = "".join(char for char in lowered if "\u3400" <= char <= "\u9fff")
    if len(cjk) == 1:
        tokens.append(cjk)
    else:
        tokens.extend(cjk[index : index + 2] for index in range(len(cjk) - 1))
    return list(dict.fromkeys(tokens))


def _as_trajectory(traj: Trajectory | dict[str, Any]) -> Trajectory:
    """宽松接受 Trajectory / dict（便于上层从 JSON 恢复后直接落盘）。"""

    if isinstance(traj, Trajectory):
        return traj
    if isinstance(traj, dict):
        return Trajectory.from_dict(traj)
    raise TypeError(f"需要 Trajectory 或 dict，收到 {type(traj)!r}")


def _entry_text(entry: ExperienceEntry) -> str:
    parts = [
        entry.task_type,
        entry.strategy,
        entry.conditions,
        entry.failure_prevention,
        " ".join(entry.env_tags),
    ]
    return "\n".join(part for part in parts if part)


def _row_to_entry(row: sqlite3.Row) -> ExperienceEntry:
    return ExperienceEntry(
        exp_id=str(row["exp_id"]),
        level=str(row["level"]),
        task_type=str(row["task_type"]),
        env_tags=_json_list(row["env_tags"]),
        strategy=str(row["strategy"]),
        conditions=str(row["conditions"]),
        failure_prevention=str(row["failure_prevention"]),
        source_trajectory_ids=_json_list(row["source_trajectory_ids"]),
        success_count=int(row["success_count"] or 0),
        fail_count=int(row["fail_count"] or 0),
        status=str(row["status"]),
        ts=str(row["ts"]),
    )


def _telemetry_sync_level() -> str:
    """学习/经验遥测库的 SQLite 同步级别（默认 OFF，可用 DAH_TELEMETRY_SYNC 覆盖）。

    为什么默认 OFF：本机 fsync 实测约 170ms/次，WAL+NORMAL 下每次 open→写→close
    要 ~500ms（close 触发的 checkpoint 也要 fsync），decode 这类高频调用被拖到 0.8~2.3s。
    这份库只存可重建的学习遥测，断电丢最近若干条可接受；改 OFF 后同样写入 8ms（64 倍）。
    要传统持久性语义：DAH_TELEMETRY_SYNC=NORMAL。
    """

    raw = (os.environ.get("DAH_TELEMETRY_SYNC") or "OFF").strip().upper()
    return raw if raw in {"OFF", "NORMAL", "FULL", "EXTRA"} else "OFF"


class ExperienceStore:
    """SQLite 经验库：L0 轨迹、L1 反思、L2 跨任务规律 + 治理/检索。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        target = Path(db_path) if db_path is not None else Path(paths.EXP_DB)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._path = target
        self._conn: sqlite3.Connection | None = sqlite3.connect(str(target))
        # isolation_level=None：写入立即提交，规避“忘记 commit 导致数据丢失”。
        self._conn.isolation_level = None
        self._conn.row_factory = sqlite3.Row
        # ⚠️ 必须配 WAL + 低同步级别。autocommit 配默认 journal_mode=delete 时，
        # 每条 DML 都是独立事务（建日志→写→fsync→删日志），单条实测约 173ms；
        # decode 一次的经验沉淀要走十几条语句，2 秒延迟里有 98% 来自这里。
        # 本机 fsync 极慢（约 170ms/次），连 close 触发的 WAL checkpoint 都要 360ms，
        # 所以默认 synchronous=OFF（这份库只存可重建的学习遥测，不是用户数据）；
        # 要传统持久性语义设 DAH_TELEMETRY_SYNC=NORMAL。
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(f"PRAGMA synchronous={_telemetry_sync_level()}")
        except sqlite3.Error:
            pass  # PRAGMA 失败不影响功能，只影响速度
        self._conn.executescript(_SCHEMA)

    # ---------------------------------------------------------------- 基础
    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("ExperienceStore 已关闭（close() 后不能再读写）")
        return self._conn

    def close(self) -> None:
        """关闭连接（幂等）。"""

        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "ExperienceStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------------------------------------------------------- L0 轨迹
    def record_trajectory(self, traj: Trajectory | dict[str, Any]) -> str:
        """L0：轨迹落盘（同 traj_id 覆盖更新）；返回 traj_id。"""

        conn = self._require_conn()
        traj = _as_trajectory(traj)
        traj_id = str(traj.traj_id or "").strip() or short_id("traj")
        traj.traj_id = traj_id
        payload = json_dumps(traj.to_dict())
        conn.execute(
            """
            INSERT INTO trajectories (traj_id, task_type, goal, project_key, result, duration_ms, ts, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(traj_id) DO UPDATE SET
                task_type=excluded.task_type, goal=excluded.goal, project_key=excluded.project_key,
                result=excluded.result, duration_ms=excluded.duration_ms, ts=excluded.ts,
                payload=excluded.payload
            """,
            (
                traj_id,
                str(traj.task_type or ""),
                str(traj.goal or ""),
                str(traj.project_key or ""),
                str(traj.result or "unknown"),
                int(traj.duration_ms or 0),
                str(traj.ts or ""),
                payload,
            ),
        )
        return traj_id

    def trajectories(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """按落盘顺序返回最近 N 条轨迹（最新在前；确定性，不比较时间字符串）。"""

        conn = self._require_conn()
        safe_limit = max(1, min(int(limit or 20), 500))
        rows = conn.execute(
            "SELECT payload FROM trajectories ORDER BY seq DESC LIMIT ?", (safe_limit,)
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                value = json.loads(str(row["payload"]))
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                result.append(value)
        return result

    # ---------------------------------------------------------------- 经验写入
    def add(self, entry: ExperienceEntry) -> str:
        """写入/覆盖单条经验（同 exp_id 后者覆盖）；返回 exp_id。"""

        conn = self._require_conn()
        exp_id = str(entry.exp_id or "").strip() or short_id("exp")
        entry.exp_id = exp_id
        conn.execute(
            """
            INSERT INTO experiences (
                exp_id, level, task_type, env_tags, strategy, conditions, failure_prevention,
                source_trajectory_ids, success_count, fail_count, status, ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(exp_id) DO UPDATE SET
                level=excluded.level, task_type=excluded.task_type, env_tags=excluded.env_tags,
                strategy=excluded.strategy, conditions=excluded.conditions,
                failure_prevention=excluded.failure_prevention,
                source_trajectory_ids=excluded.source_trajectory_ids,
                success_count=excluded.success_count, fail_count=excluded.fail_count,
                status=excluded.status, ts=excluded.ts
            """,
            _entry_params(entry),
        )
        return exp_id

    def _insert_entry_if_absent(self, entry: ExperienceEntry) -> bool:
        """仅当 exp_id 不存在时插入；返回是否真的插入（reflect/promote 幂等用）。"""

        conn = self._require_conn()
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO experiences (
                exp_id, level, task_type, env_tags, strategy, conditions, failure_prevention,
                source_trajectory_ids, success_count, fail_count, status, ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            _entry_params(entry),
        )
        return cursor.rowcount > 0

    # ---------------------------------------------------------------- L1 反思
    def reflect(self, traj: Trajectory | dict[str, Any]) -> list[ExperienceEntry]:
        """L1：从单条轨迹的门禁失败/阶段结果确定性提炼经验（内容必须来自轨迹证据）。"""

        traj = _as_trajectory(traj)
        self.record_trajectory(traj)
        traj_id = str(traj.traj_id or "")
        task_type = str(traj.task_type or "unknown")
        result = str(traj.result or "unknown")
        gate_reports = [report for report in traj.gate_reports if isinstance(report, dict)]
        entries: list[ExperienceEntry] = []

        failed_gates = [report for report in gate_reports if not _gate_passed(report)]
        if failed_gates:
            for index, report in enumerate(failed_gates):
                diag = diagnose_gate(report)
                kind = str(report.get("kind") or "milestone")
                seq = report.get("milestone_seq")
                attribution = report.get("attribution") if isinstance(report.get("attribution"), dict) else {}
                evidence_detail = clip(
                    normalize_space(
                        str(attribution.get("detail") or report.get("reason") or report.get("detail") or "")
                    ),
                    300,
                )
                actions = repair_actions(diag, attempt=0)
                top_location = str(diag.candidates[0].get("location")) if diag.candidates else "（未定位）"
                gate_name = f"{kind} L{seq}" if seq not in (None, "") else kind
                entry = ExperienceEntry(
                    exp_id=_deterministic_id("L1", traj_id, f"gate:{kind}:{seq}", diag.category, str(index)),
                    level="L1",
                    task_type=task_type,
                    env_tags=["python", f"result:{result}", f"category:{diag.category}", f"gate:{kind}"],
                    strategy=(
                        f"{gate_name} 门禁失败（{CATEGORY_CN.get(diag.category, diag.category)}）："
                        f"先按归因修 {top_location}，再重跑同一门禁"
                    ),
                    conditions=(
                        f"轨迹 {traj_id}：result={result}；门禁={_gate_ref(report)}；"
                        f"归因={diag.category}；证据：{evidence_detail or '（门禁报告无 detail）'}"
                    ),
                    failure_prevention="；".join(actions[:2]) or "按归因修复后重跑门禁",
                    source_trajectory_ids=[traj_id],
                    success_count=0,
                    fail_count=0,
                )
                entries.append(entry)
        else:
            entry = self._aggregate_entry(traj)
            if entry is not None:
                entries.append(entry)

        created: list[ExperienceEntry] = []
        for entry in entries:
            if self._insert_entry_if_absent(entry):
                created.append(entry)
        return created

    def _aggregate_entry(self, traj: Trajectory) -> ExperienceEntry | None:
        """没有失败门禁时：按阶段结果/成功门禁生成一条轨迹级 L1 反思。"""

        traj_id = str(traj.traj_id or "")
        task_type = str(traj.task_type or "unknown")
        result = str(traj.result or "unknown")
        phases = [phase for phase in traj.phases if isinstance(phase, dict)]
        gate_reports = [report for report in traj.gate_reports if isinstance(report, dict)]
        if result == "unknown" and not phases and not gate_reports:
            return None

        phase_labels: list[str] = []
        for phase in phases:
            name = str(phase.get("phase") or phase.get("name") or "phase")
            status = str(phase.get("status") or "")
            phase_labels.append(f"{name}({status})" if status else name)
        failed_phases = [
            str(phase.get("phase") or phase.get("name") or "phase")
            for phase in phases
            if str(phase.get("status") or "").lower() in _FAIL_PHASE_STATUSES
        ]
        gate_refs = [_gate_ref(report) for report in gate_reports]
        phase_sequence = " → ".join(phase_labels) if phase_labels else "（无阶段记录）"

        env_tags = ["python", f"result:{result}"]
        env_tags.extend(f"gate:{str(report.get('kind') or 'milestone')}" for report in gate_reports)
        if failed_phases:
            env_tags.append("phase:failed")

        if result == "success":
            strategy = f"{task_type} 任务按阶段顺序执行并完成：{phase_sequence}"
            prevention = "保持该执行顺序：每道门禁通过后再进入下一阶段"
        elif failed_phases:
            strategy = f"{task_type} 任务在阶段 {', '.join(failed_phases)} 失败：{phase_sequence}"
            prevention = "失败阶段对应的验收测试/门禁全部通过后再继续下一阶段"
        else:
            strategy = f"{task_type} 任务结果 {result}：{phase_sequence}"
            prevention = "下一轮先复跑失败阶段的验收检查，再继续后续阶段"

        conditions_parts = [
            f"轨迹 {traj_id}：result={result}",
            f"阶段状态：{phase_sequence}",
            f"门禁：{'; '.join(gate_refs) if gate_refs else '无门禁记录'}",
        ]
        entry = ExperienceEntry(
            exp_id=_deterministic_id("L1", traj_id, "aggregate", result),
            level="L1",
            task_type=task_type,
            env_tags=env_tags,
            strategy=strategy,
            conditions="；".join(conditions_parts),
            failure_prevention=prevention,
            source_trajectory_ids=[traj_id],
            success_count=0,
            fail_count=0,
        )
        return entry

    # ---------------------------------------------------------------- L2 归纳
    def promote(self) -> list[ExperienceEntry]:
        """L2：把 >=2 条同 task_type 的 L1 反思归纳成跨任务规律（幂等，不重复生成）。"""

        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM experiences WHERE level='L1' AND status='active' ORDER BY seq ASC"
        ).fetchall()
        groups: dict[str, list[ExperienceEntry]] = {}
        for row in rows:
            entry = _row_to_entry(row)
            groups.setdefault(entry.task_type, []).append(entry)

        created: list[ExperienceEntry] = []
        for task_type in sorted(groups):
            items = groups[task_type]
            if len(items) < 2:
                continue
            category_counter: Counter[str] = Counter()
            for entry in items:
                for tag in entry.env_tags:
                    if tag.startswith("category:"):
                        category_counter[tag.split(":", 1)[1]] += 1
            top_category = ""
            if category_counter:
                top_category = sorted(category_counter.items(), key=lambda pair: (-pair[1], pair[0]))[0][0]
            exp_id = _deterministic_id("L2", task_type, top_category)
            exists = conn.execute("SELECT 1 FROM experiences WHERE exp_id = ?", (exp_id,)).fetchone()
            if exists:
                continue

            prevention_counter: Counter[str] = Counter(
                entry.failure_prevention for entry in items if entry.failure_prevention
            )
            top_prevention = ""
            if prevention_counter:
                top_prevention = sorted(prevention_counter.items(), key=lambda pair: (-pair[1], pair[0]))[0][0]
            trajectory_ids = sorted({traj_id for entry in items for traj_id in entry.source_trajectory_ids})
            source_entries = sorted(entry.exp_id for entry in items)

            if top_category:
                strategy = (
                    f"跨任务规律（{task_type}）：{len(items)} 条轨迹反思中重复出现"
                    f"{CATEGORY_CN.get(top_category, top_category)}类失败，"
                    "优先按该类别归因修复后再重跑门禁"
                )
            else:
                strategy = f"跨任务规律（{task_type}）：{len(items)} 条轨迹反思显示同一执行路径需在门禁通过后再推进"
            entry = ExperienceEntry(
                exp_id=exp_id,
                level="L2",
                task_type=task_type,
                env_tags=["python", "level:L2", f"task_type:{task_type}"]
                + ([f"category:{top_category}"] if top_category else []),
                strategy=strategy,
                conditions=(
                    f"归纳自 {len(items)} 条 L1 条目：{', '.join(source_entries[:8])}；"
                    f"覆盖轨迹：{', '.join(trajectory_ids[:10])}"
                ),
                failure_prevention=top_prevention,
                source_trajectory_ids=trajectory_ids,
                success_count=0,
                fail_count=0,
            )
            if self._insert_entry_if_absent(entry):
                created.append(entry)
        return created

    # ---------------------------------------------------------------- 检索
    def search(self, query: str, *, task_type: str = "", limit: int = 5) -> list[ExperienceEntry]:
        """按任务类型 + 环境标签 + 文本相关度检索 active 经验（deprecated 不返回）。"""

        conn = self._require_conn()
        safe_limit = max(1, min(int(limit or 5), 100))
        sql = "SELECT * FROM experiences WHERE status='active'"
        params: list[Any] = []
        if task_type:
            sql += " AND task_type = ?"
            params.append(task_type)
        rows = conn.execute(sql + " ORDER BY seq ASC", tuple(params)).fetchall()
        entries = [_row_to_entry(row) for row in rows]

        query_text = (query or "").strip()
        query_terms = _tokens(query_text)
        query_lower = query_text.lower()
        scored: list[tuple[float, ExperienceEntry]] = []
        for entry in entries:
            doc_text = _entry_text(entry)
            doc_lower = doc_text.lower()
            score = 0.0
            if query_terms:
                doc_terms = set(_tokens(doc_text))
                score += sum(1.0 for term in query_terms if term in doc_terms)
                if query_lower and query_lower in doc_lower:
                    score += 1.0
                for tag in entry.env_tags:
                    if tag.lower() and tag.lower() in query_lower:
                        score += 0.5
            if task_type and entry.task_type == task_type:
                score += 2.0
            scored.append((score, entry))

        if query_terms:
            scored = [item for item in scored if item[0] > 0]
        scored.sort(key=lambda item: (-item[0], item[1].exp_id))
        return [entry for _score, entry in scored[:safe_limit]]

    # ---------------------------------------------------------------- 治理 / 统计
    def governance(self, *, dry_run: bool = False) -> dict[str, Any]:
        """治理：usage<2 且 fail>=success 的经验标 deprecated，输出审计统计。

        usage = success_count + fail_count（来自 mark_used 的反馈）；
        usage==0 的条目属于“尚未被验证”，只记录在 insufficient_evidence，不淘汰。

        `dry_run=True` 时**只报告不写库**（不把 status 改成 deprecated）。
        为什么加它：治理会改数据，而调用方（`learn sub=govern`）原先直接执行、
        没有确认步骤（第 39 轮实测同类问题的 prune 一次删了 153 条）。
        """

        conn = self._require_conn()
        rows = conn.execute("SELECT * FROM experiences ORDER BY seq ASC").fetchall()
        deprecated_now: list[str] = []
        insufficient: list[str] = []
        scores: list[float] = []
        for row in rows:
            entry = _row_to_entry(row)
            if entry.status != "active":
                continue
            usage = entry.success_count + entry.fail_count
            if usage == 0:
                insufficient.append(entry.exp_id)
                continue
            scores.append(entry.score)
            if usage < 2 and entry.fail_count >= entry.success_count:
                deprecated_now.append(entry.exp_id)
        if deprecated_now and not dry_run:
            placeholders = ",".join("?" for _ in deprecated_now)
            conn.execute(
                f"UPDATE experiences SET status='deprecated' WHERE exp_id IN ({placeholders})",
                tuple(deprecated_now),
            )

        total = conn.execute("SELECT COUNT(*) FROM experiences").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM experiences WHERE status='active'").fetchone()[0]
        deprecated_total = conn.execute(
            "SELECT COUNT(*) FROM experiences WHERE status='deprecated'"
        ).fetchone()[0]
        by_level_rows = conn.execute(
            "SELECT level, COUNT(*) AS n FROM experiences GROUP BY level ORDER BY level"
        ).fetchall()
        return {
            "scanned": len(rows),
            "deprecated": sorted(deprecated_now),
            "deprecated_count": len(deprecated_now),
            "insufficient_evidence": sorted(insufficient),
            "insufficient_count": len(insufficient),
            "total": int(total),
            "active": int(active),
            "deprecated_total": int(deprecated_total),
            "avg_score": round(sum(scores) / len(scores), 3) if scores else 0.0,
            "by_level": {str(row["level"]): int(row["n"]) for row in by_level_rows},
        }

    def stats(self) -> dict[str, Any]:
        """经验库统计（确定性；不含时间戳）。"""

        conn = self._require_conn()
        by_level_rows = conn.execute(
            "SELECT level, COUNT(*) AS n FROM experiences GROUP BY level ORDER BY level"
        ).fetchall()
        by_status_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM experiences GROUP BY status ORDER BY status"
        ).fetchall()
        by_task_rows = conn.execute(
            "SELECT task_type, COUNT(*) AS n FROM experiences GROUP BY task_type ORDER BY task_type"
        ).fetchall()
        scored = [entry for entry in self._all_entries() if entry.success_count + entry.fail_count > 0]
        return {
            "db": str(self._path),
            "trajectories": int(conn.execute("SELECT COUNT(*) FROM trajectories").fetchone()[0]),
            "experiences": int(conn.execute("SELECT COUNT(*) FROM experiences").fetchone()[0]),
            "by_level": {"L1": 0, "L2": 0, **{str(row["level"]): int(row["n"]) for row in by_level_rows}},
            "by_status": {"active": 0, "deprecated": 0, **{str(row["status"]): int(row["n"]) for row in by_status_rows}},
            "by_task_type": {str(row["task_type"]): int(row["n"]) for row in by_task_rows},
            "avg_score": round(sum(entry.score for entry in scored) / len(scored), 3) if scored else 0.0,
        }

    def _all_entries(self) -> list[ExperienceEntry]:
        conn = self._require_conn()
        rows = conn.execute("SELECT * FROM experiences ORDER BY seq ASC").fetchall()
        return [_row_to_entry(row) for row in rows]

    # ---------------------------------------------------------------- 使用反馈
    def mark_used(self, exp_id: str, *, success: bool) -> bool:
        """记录一次“经验被使用”的反馈（供 governance 统计）；返回是否命中条目。"""

        conn = self._require_conn()
        column = "success_count" if success else "fail_count"
        cursor = conn.execute(
            f"UPDATE experiences SET {column} = {column} + 1 WHERE exp_id = ?", (str(exp_id or ""),)
        )
        return cursor.rowcount > 0


def _entry_params(entry: ExperienceEntry) -> tuple[Any, ...]:
    return (
        entry.exp_id,
        entry.level,
        entry.task_type,
        json_dumps(list(entry.env_tags)),
        entry.strategy,
        entry.conditions,
        entry.failure_prevention,
        json_dumps(list(entry.source_trajectory_ids)),
        int(entry.success_count or 0),
        int(entry.fail_count or 0),
        entry.status,
        entry.ts,
    )


# ---------------------------------------------------------------------------
# codebank 复用（用户已有 <slm2-root>\data\codebank；不可用必须降级不抛异常）
# ---------------------------------------------------------------------------
def search_codebank(query: str, limit: int = 2) -> list[dict[str, Any]]:
    """检索用户已有 codebank（验证过的代码模式/项目经验）；任何异常都降级为空列表。"""

    text = str(query or "").strip()
    if not text:
        return []
    try:
        safe_limit = max(1, min(int(limit or 2), 20))
    except (TypeError, ValueError):
        safe_limit = 2
    try:
        if not paths.codebank_available():
            return []
    except Exception:  # pragma: no cover - 探测本身失败也降级
        return []

    sidecar = str(paths.GUARD_SIDECAR)
    added = False
    try:
        if sidecar and sidecar not in sys.path:
            sys.path.insert(0, sidecar)
            added = True
        module = importlib.import_module("slm_tools.codebank")
        raw = module.search(text, limit=safe_limit)
    except Exception:
        # 导入失败/检索失败/目录缺失：降级为空，绝不影响主流程。
        if added:
            try:
                sys.path.remove(sidecar)
            except ValueError:
                pass
        return []

    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    if not isinstance(raw, list):
        return []
    for item in raw:
        if not isinstance(item, dict):
            continue
        record = {
            "title": str(item.get("title") or ""),
            "tags": [str(tag) for tag in (item.get("tags") or []) if str(tag)],
            "kind": str(item.get("kind") or ""),
            "path": str(item.get("path") or ""),
            "score": float(item.get("score") or 0.0),
            "text": str(item.get("text") or ""),
        }
        key = (record["title"], record["path"])
        if key in seen:
            continue
        seen.add(key)
        results.append(record)
        if len(results) >= safe_limit:
            break
    return results
