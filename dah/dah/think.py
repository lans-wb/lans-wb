"""可输出的「大声思考」trace：确定性步骤流水 + 追加式 JSONL + 中文渲染。

OWNED BY teammate: knowledge（task-12）。设计目标（与 DAH 全系统一致）：

- **不是 LLM 生成文本**：每一步都由上游确定性模块（reason 规则引擎 / 决策分析 /
  工具回执 / 门禁结果）显式调用 `step()` 写入；`title/detail` 只允许拼接调用方
  传入的真实结果字段，本模块不做任何推断或补写；
- **可审计**：`Thought` 有连续 `seq` 与 `ts`；`evidence` 记录证据 id；`data` 放
  结构化原始值（便于 JSON 消费），不参与渲染推理；
- **追加式落盘**：给定 `workspace`（或显式 `path`）时，`step()` 立即把该步以单行
  JSON 追加到 `<workspace>/.dah/thoughts.jsonl`；`flush()` 幂等（补齐任何未落盘
  缓冲后清空，第二次调用不会再写入重复行）；
- **确定性渲染**：`render()` 只按 seq 顺序拼装字段，无随机/无时间参与排序；
  同一 trace 永远渲染出同一文本。

公开接口（Lead 接线契约，勿改签名）：
    @dataclass
    class Thought:
        seq: int; ts: str; kind: str; title: str; detail: str = ""
        evidence: list[str]; decision: str = ""
        confidence: float | None; ms: float | None; data: dict

    class ThoughtTrace:
        __init__(workspace=None, path=None, reporter=None)
        step(kind, title, detail="", *, evidence=(), decision="",
             confidence=None, ms=None, data=None) -> Thought
        flush() -> None
        to_list() -> list[dict]
        render(*, verbose=False) -> str
        from_file(path) -> ThoughtTrace          # classmethod
        summary() -> dict

示例：
    trace = ThoughtTrace(workspace="data/projects/demo")
    trace.step("observation", "抽取 1 条观测", "证据链 1 行", evidence=("ev1",))
    trace.step("conclusion", "结论：导入失败", "缺少模块 requests", confidence=0.846)
    trace.flush()
    print(trace.render())
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .util import json_dumps, now_iso

__all__ = ["Thought", "ThoughtTrace", "THOUGHTS_FILENAME", "RENDER_KINDS_CN"]

#: 追加式思考流文件名（相对 workspace）。
THOUGHTS_FILENAME = "thoughts.jsonl"

#: kind → 中文标签（仅用于渲染；未知 kind 原样显示）。
RENDER_KINDS_CN: dict[str, str] = {
    "observation": "观测",
    "rule": "规则",
    "hypothesis": "假设",
    "contradiction": "矛盾",
    "diagnosis": "诊断",
    "pending": "待验证",
    "probe": "探针",
    "criteria": "准则",
    "option": "选项",
    "dominance": "支配",
    "sensitivity": "敏感度",
    "robust": "稳健性",
    "decision": "决策",
    "spec_finding": "规约发现",
    "spec_summary": "规约体检",
    "impact": "影响",
    "risk": "风险",
    "conclusion": "结论",
    "note": "说明",
}

_DETAIL_PREVIEW = 220
_EVIDENCE_PREVIEW = 8


# ---------------------------------------------------------------------------
# Thought
# ---------------------------------------------------------------------------
@dataclass
class Thought:
    """一步思考（字段由调用方显式提供，本类不做推理）。"""

    seq: int
    ts: str
    kind: str
    title: str
    detail: str = ""
    evidence: list[str] = field(default_factory=list)
    decision: str = ""
    confidence: float | None = None
    ms: float | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": int(self.seq),
            "ts": str(self.ts),
            "kind": str(self.kind),
            "title": str(self.title),
            "detail": str(self.detail),
            "evidence": [str(item) for item in self.evidence],
            "decision": str(self.decision),
            "confidence": _round_float(self.confidence, 6),
            "ms": _round_float(self.ms, 3),
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "Thought | None":
        """从 JSON dict 宽松恢复；非法/缺关键字段返回 None（不抛异常）。"""

        if not isinstance(payload, dict):
            return None
        try:
            seq = int(payload.get("seq"))
        except (TypeError, ValueError):
            return None
        kind = str(payload.get("kind") or "").strip()
        title = str(payload.get("title") or "").strip()
        if not kind or not title:
            return None
        evidence_raw = payload.get("evidence")
        evidence = [str(item) for item in evidence_raw] if isinstance(evidence_raw, list) else []
        data_raw = payload.get("data")
        return cls(
            seq=seq,
            ts=str(payload.get("ts") or ""),
            kind=kind,
            title=title,
            detail=str(payload.get("detail") or ""),
            evidence=evidence,
            decision=str(payload.get("decision") or ""),
            confidence=_round_float(_as_float_or_none(payload.get("confidence")), 6),
            ms=_round_float(_as_float_or_none(payload.get("ms")), 3),
            data=dict(data_raw) if isinstance(data_raw, dict) else {},
        )


# ---------------------------------------------------------------------------
# ThoughtTrace
# ---------------------------------------------------------------------------
class ThoughtTrace:
    """思考步骤流水：内存列表 + 可选追加式 JSONL 落盘。"""

    def __init__(
        self,
        workspace: str | Path | None = None,
        path: str | Path | None = None,
        reporter: Callable[[str], None] | None = None,
    ) -> None:
        if path is not None:
            self._path: Path | None = Path(path)
        elif workspace is not None:
            self._path = Path(workspace) / ".dah" / THOUGHTS_FILENAME
        else:
            self._path = None
        self._thoughts: list[Thought] = []
        self._pending: list[Thought] = []
        self._seq = 0
        self.reporter = reporter
        # 若目标文件已存在（同一 workspace 的第二次运行），序号从已有最大值继续，
        # 避免追加时出现重复 seq；历史步骤不在本次内存里（用 from_file 载入）。
        if self._path is not None:
            self._seq = _max_seq_in_file(self._path)

    # ---------------------------------------------------------------- 属性
    @property
    def path(self) -> Path | None:
        """落盘路径（None 表示仅内存）。"""

        return self._path

    @property
    def thoughts(self) -> list[Thought]:
        return list(self._thoughts)

    def __len__(self) -> int:
        return len(self._thoughts)

    def __iter__(self):
        return iter(self._thoughts)

    def __getitem__(self, index: int) -> Thought:
        return self._thoughts[index]

    # ---------------------------------------------------------------- 写入
    def step(
        self,
        kind: str,
        title: str,
        detail: str = "",
        *,
        evidence: Iterable[str] = (),
        decision: str = "",
        confidence: float | None = None,
        ms: float | None = None,
        data: dict[str, Any] | None = None,
    ) -> Thought:
        """追加一步思考（立即返回 Thought；有路径时立即追加写入 JSONL）。"""

        self._seq += 1
        thought = Thought(
            seq=self._seq,
            ts=now_iso(),
            kind=str(kind or "note"),
            title=str(title or ""),
            detail=str(detail or ""),
            evidence=[str(item) for item in (evidence or ()) if str(item)],
            decision=str(decision or ""),
            confidence=_round_float(_as_float_or_none(confidence), 6),
            ms=_round_float(_as_float_or_none(ms), 3),
            data=dict(data or {}),
        )
        self._thoughts.append(thought)
        self._pending.append(thought)
        self._write_pending()
        if self.reporter is not None:
            try:
                self.reporter(f"[{thought.seq}] {thought.kind}: {thought.title}")
            except Exception:  # noqa: BLE001 - 上报失败不影响思考流
                pass
        return thought

    def flush(self) -> None:
        """把未落盘步骤追加到 JSONL（幂等：无待写内容时不产生任何行）。"""

        self._write_pending()

    # ---------------------------------------------------------------- 查询/渲染
    def to_list(self) -> list[dict[str, Any]]:
        """返回全部步骤的 dict 列表（JSON 友好）。"""

        return [thought.to_dict() for thought in self._thoughts]

    def render(self, *, verbose: bool = False) -> str:
        """渲染成人类可读中文思考流（同一 trace 输出稳定）。"""

        header = f"# 思考流（共 {len(self._thoughts)} 步）"
        if not self._thoughts:
            return header + "\n（没有思考步骤：没有可推理的输入，或未执行推理）"
        lines: list[str] = [header]
        for thought in self._thoughts:
            label = RENDER_KINDS_CN.get(thought.kind, thought.kind)
            lines.append(f"{thought.seq}. [{label}] {thought.title}")
            detail = thought.detail if verbose else _clip(thought.detail, _DETAIL_PREVIEW)
            if detail:
                lines.append(f"   细节：{detail}")
            if thought.evidence:
                shown = thought.evidence if verbose else thought.evidence[:_EVIDENCE_PREVIEW]
                suffix = "" if verbose or len(thought.evidence) <= _EVIDENCE_PREVIEW else "…"
                lines.append("   证据：" + "、".join(f"[{item}]" for item in shown) + suffix)
            if thought.decision:
                decision = thought.decision if verbose else _clip(thought.decision, _DETAIL_PREVIEW)
                lines.append(f"   采用：{decision}")
            if thought.confidence is not None:
                lines.append(f"   置信度：{thought.confidence:.3f}")
            if thought.ms is not None:
                lines.append(f"   耗时：{thought.ms:.1f}ms")
            if verbose and thought.data:
                lines.append("   数据：" + json_dumps(thought.data, indent=None))
        return "\n".join(lines)

    # ---------------------------------------------------------------- 汇总
    def summary(self) -> dict[str, Any]:
        """思考流统计（确定性；含落盘路径与置信度区间）。"""

        kinds: dict[str, int] = {}
        evidences: list[str] = []
        confidences: list[float] = []
        ms_values: list[float] = []
        decisions = 0
        for thought in self._thoughts:
            kinds[thought.kind] = kinds.get(thought.kind, 0) + 1
            for item in thought.evidence:
                if item not in evidences:
                    evidences.append(item)
            if thought.confidence is not None:
                confidences.append(float(thought.confidence))
            if thought.ms is not None:
                ms_values.append(float(thought.ms))
            if thought.decision:
                decisions += 1
        confidence_summary: dict[str, Any] = {
            "min": round(min(confidences), 6) if confidences else None,
            "max": round(max(confidences), 6) if confidences else None,
            "avg": round(sum(confidences) / len(confidences), 6) if confidences else None,
        }
        return {
            "steps": len(self._thoughts),
            "kinds": {key: kinds[key] for key in sorted(kinds)},
            "evidence_unique": len(evidences),
            "decisions": decisions,
            "confidence": confidence_summary,
            "ms_total": round(sum(ms_values), 3) if ms_values else 0.0,
            "path": str(self._path) if self._path is not None else "",
        }

    # ---------------------------------------------------------------- 构造
    @classmethod
    def from_file(cls, path: str | Path) -> "ThoughtTrace":
        """从 JSONL 文件恢复 trace（坏行跳过，不抛异常）；返回对象继续追加到同文件。"""

        trace = cls(path=path)
        target = Path(path)
        if not target.is_file():
            return trace
        loaded: list[Thought] = []
        try:
            handle = target.open("r", encoding="utf-8", errors="replace")
        except OSError:
            return trace
        with handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except ValueError:
                    continue
                thought = Thought.from_dict(payload)
                if thought is not None:
                    loaded.append(thought)
        if loaded:
            trace._thoughts = loaded
            trace._seq = max(_max_seq_in_file(target), max(item.seq for item in loaded))
        return trace

    # ---------------------------------------------------------------- 内部
    def _write_pending(self) -> None:
        if not self._pending or self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8", newline="\n") as handle:
            for thought in self._pending:
                handle.write(json_dumps(thought.to_dict()) + "\n")
        self._pending.clear()


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _max_seq_in_file(path: Path) -> int:
    """读取已有 JSONL 的最大 seq（文件不存在/不可读时返回 0）。"""

    if not path.is_file():
        return 0
    maximum = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                try:
                    maximum = max(maximum, int(payload.get("seq")))
                except (TypeError, ValueError):
                    continue
    except OSError:
        return maximum
    return maximum


def _as_float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round_float(value: float | None, digits: int) -> float | None:
    return None if value is None else round(float(value), digits)


def _clip(text: str, limit: int) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"
