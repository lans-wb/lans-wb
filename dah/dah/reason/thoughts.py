"""reason 思考转写门面：把推理/决策结果变成「大声思考」步骤。

OWNED BY teammate: knowledge（task-12）。本模块只做**转发**，实现放在
`dah/reason/explain.py`（不破坏既有 API）：

    from dah.reason.thoughts import reasoning_thoughts, decision_thoughts, record_reasoning

    trace = ThoughtTrace(workspace=workspace)
    record_reasoning(trace, analyze_text(error_text))   # 逐个 step() 写入
    print(trace.render())

约束：思考项固定键 `kind/title/detail/evidence/decision/confidence`；所有数值来自
结果字段（detail 中标注来源，如 `hypotheses[0].posterior`），不编造。
"""

from __future__ import annotations

from typing import Any

from .explain import decision_thoughts, reasoning_thoughts

__all__ = [
    "reasoning_thoughts",
    "decision_thoughts",
    "record_reasoning",
    "record_decision",
    "THOUGHT_KEYS",
]

#: 思考项固定键（与 explain._THOUGHT_KEYS 保持一致）。
THOUGHT_KEYS = ("kind", "title", "detail", "evidence", "decision", "confidence")


def _record(trace: Any, thoughts: list[dict[str, Any]]) -> int:
    """把思考项逐条写入 ThoughtTrace（鸭子类型：只要求有 step 方法）。"""

    step = getattr(trace, "step", None)
    if not callable(step):
        raise TypeError("trace 必须提供 step()（如 dah.think.ThoughtTrace）")
    count = 0
    for item in thoughts:
        step(
            item.get("kind", "note"),
            item.get("title", ""),
            item.get("detail", ""),
            evidence=item.get("evidence") or (),
            decision=item.get("decision", ""),
            confidence=item.get("confidence"),
        )
        count += 1
    return count


def record_reasoning(trace: Any, result: Any) -> int:
    """把 `reasoning_thoughts(result)` 写入 trace，返回写入步数。"""

    return _record(trace, reasoning_thoughts(result))


def record_decision(trace: Any, result: Any) -> int:
    """把 `decision_thoughts(result)` 写入 trace，返回写入步数。"""

    return _record(trace, decision_thoughts(result))
