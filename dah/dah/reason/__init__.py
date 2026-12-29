"""reason 包：确定性推理引擎（证据图 + 规则前向链 + 溯因 + 最小诊断集 + 决策 + 探针）。

OWNED BY teammate: knowledge。对外公开 API（CLI / MCP server 直接复用）：

    # 证据图
    EvidenceGraph()
    graph.add_evidence(text, *, source="", weight=1.0, tags=None, meta=None, node_id="", observation=False) -> str
    graph.add_hypothesis(text, *, category="", prior=0.0, tags=None, meta=None, node_id="") -> str
    graph.link(src, dst, relation, *, weight=1.0, rule="") -> bool
    graph.to_dict() / EvidenceGraph.from_dict(data)

    # 规则引擎
    RuleEngine(rules).run(observations) -> EngineResult
    evaluate_text(text, rules=None) -> EngineResult
    FAILURE_RULES / PLANNING_RULES / default_rules()

    # 溯因 / 探针
    rank_hypotheses(graph) -> list[dict]
    minimal_diagnoses(graph, *, max_candidates=12, max_combinations=4096) -> list[list[str]]
    cover_details(graph, ...) -> dict
    next_probe(graph, ranked=None) -> dict

    # 决策
    rank_options(options, criteria=None, *, weights=None) -> DecisionResult

    # 分析入口
    analyze_text(text, kind="auto", *, question="", rules=None) -> ReasoningResult
    analyze_gate(gate_payload: dict) -> ReasoningResult
    critique_spec(spec: str | dict) -> dict
    risk_register(plan: dict | list) -> list[dict]

    # 渲染 / 思考转写（task-12：可输出的大声思考）
    render_reasoning(result: ReasoningResult) -> str
    reasoning_thoughts(result) -> list[dict]   # 固定键 kind/title/detail/evidence/decision/confidence
    decision_thoughts(result) -> list[dict]    # 同上；非决策结果返回 []

确定性：同输入两次 `to_dict()` 完全一致（`elapsed_ms` 固定为 0，由调用方/bench 外部计时）。
"""

from __future__ import annotations

from .abduce import CONTRADICT_FACTOR, SUPPORT_WEIGHT, cover_details, minimal_diagnoses, rank_hypotheses
from .analyze import (
    RiskRegister,
    ReasoningResultView,
    analyze_gate,
    analyze_text,
    critique_spec,
    risk_register,
)
from .decide import MAX_SENSITIVITY_DELTA, ROBUST_FLIP_DELTA, rank_options
from .evidence import RELATIONS, Edge, EvidenceGraph, Node
from .explain import decision_thoughts, reasoning_thoughts, render_reasoning
from .probe import next_probe
from .rules import (
    FAILURE_RULES,
    PLANNING_RULES,
    EngineResult,
    Fact,
    Rule,
    RuleEngine,
    default_rules,
    evaluate_text,
    match_rule,
    render_template,
    split_observations,
)

__all__ = [
    # evidence
    "RELATIONS",
    "Node",
    "Edge",
    "EvidenceGraph",
    # rules
    "Rule",
    "Fact",
    "EngineResult",
    "RuleEngine",
    "evaluate_text",
    "match_rule",
    "render_template",
    "split_observations",
    "FAILURE_RULES",
    "PLANNING_RULES",
    "default_rules",
    # abduce / probe
    "SUPPORT_WEIGHT",
    "CONTRADICT_FACTOR",
    "rank_hypotheses",
    "minimal_diagnoses",
    "cover_details",
    "next_probe",
    # decide
    "rank_options",
    "MAX_SENSITIVITY_DELTA",
    "ROBUST_FLIP_DELTA",
    # analyze
    "analyze_text",
    "analyze_gate",
    "critique_spec",
    "risk_register",
    "ReasoningResultView",
    "RiskRegister",
    # explain
    "render_reasoning",
    "reasoning_thoughts",
    "decision_thoughts",
]
