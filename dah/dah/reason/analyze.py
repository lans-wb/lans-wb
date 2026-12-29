"""推理分析入口：文本失败归因 / 门禁归因 / 规约体检 / 风险登记（FMEA）。

OWNED BY teammate: knowledge（reason 包）。

本模块是 `dah/diagnose.py`（快路径）之上的**通用确定性推理引擎**：先把输入切成观测
证据，交给 `rules.py` 的前向链规则引擎产出带 provenance 的事实，再把事实物化成证据图
（支持/反驳/解释边），最后用 `abduce.py` 做后验排序与最小诊断集、用 `probe.py` 给下一
步探针、用 `explain.py` 组装中文报告。全程不调用任何模型、不引入外部事实。

公开接口：
    analyze_text(text, kind="auto", *, question="", rules=None) -> ReasoningResult
        kind ∈ REASON_MODES（auto/failure/decision/spec/risk/impact）；auto 按关键词
        打分选择模式，全部不命中时按 failure 处理。
    analyze_gate(gate_payload: dict) -> ReasoningResult
        从 guard 门禁报告/摘要（dict）归因；会把 diagnose 快路径结论作为一条弱先验
        证据接入证据图（可审计：规则 id = seed.diagnose_gate）。
    critique_spec(spec: str | dict) -> dict
        规约体检：缺失目标/验收/约束、模糊词、约束冲突、不可测验收。
    risk_register(plan: dict | list) -> list[dict]
        FMEA 式风险登记：RPN = severity × occurrence × detection（显式 1–10 整数标尺）。

确定性约定：
- `ReasoningResult.elapsed_ms` 固定为 0（由 bench 在外部计时），保证同输入两次
  `to_dict()` 完全一致；
- 所有排序都有 (score, id) 双重键；不读取时间/随机数/文件系统。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from ..diagnose import CATEGORY_CN, diagnose_gate
from ..schemas import REASON_MODES, ReasoningResult
from .abduce import cover_details, rank_hypotheses
from .decide import rank_options
from .evidence import EvidenceGraph
from .explain import render_reasoning
from .probe import next_probe
from .rules import (
    PLANNING_RULES,
    Rule,
    RuleEngine,
    default_rules,
    split_observations,
)

__all__ = [
    "analyze_text",
    "analyze_gate",
    "critique_spec",
    "risk_register",
    "MODE_HINTS",
    "ReasoningResultView",
    "RiskRegister",
]


class ReasoningResultView(ReasoningResult):
    """`ReasoningResult` 的字典友好视图（兼容 CLI/MCP/evaluate 的 dict 读取方式）。

    仍是 `schemas.ReasoningResult` 子类（isinstance/ `to_dict()` / 渲染全部可用），
    额外支持 `result.get("hypotheses")`、`result["confidence"]`，避免上层重复判断类型。
    """

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def __getitem__(self, key: str) -> Any:
        if not hasattr(self, key):
            raise KeyError(key)
        return getattr(self, key)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and hasattr(self, key)

    def keys(self) -> list[str]:
        return list(self.to_dict().keys())


class RiskRegister(list):
    """风险登记结果（`list[dict]`），额外提供 `to_dict()` 以适配 CLI 的 dict 分支。"""

    def to_dict(self) -> dict[str, Any]:
        items = list(self)
        max_rpn = max((int(item.get("rpn") or 0) for item in items), default=0)
        return {
            "risks": items,
            "count": len(items),
            "max_rpn": max_rpn,
            "text": _risk_markdown(items),
        }


#: 模式判定关键词（用于 kind="auto"；越高越优先）。
MODE_HINTS: dict[str, tuple[str, ...]] = {
    "decision": ("决策", "选择", "方案", "权衡", "选型", "取舍", "还是", "对比", "投票"),
    "spec": ("需求", "规格", "验收标准", "约束", "澄清", "用户要求", "范围"),
    "risk": ("计划", "排期", "里程碑", "风险", "任务拆解", "实施步骤", "依赖"),
    "impact": ("影响面", "波及", "调用方", "重构影响", "改动影响"),
    "failure": ("error", "failed", "traceback", "报错", "失败", "超时", "缺文件", "异常"),
}

_MODE_ORDER = ("decision", "spec", "risk", "impact", "failure")

_RULE_ID_SEED = "seed.diagnose_gate"

# ---------------------------------------------------------------------------
# 模式判定
# ---------------------------------------------------------------------------
def _resolve_mode(text: str, kind: str) -> str:
    requested = str(kind or "auto").strip().lower()
    if requested in REASON_MODES and requested != "auto":
        return requested
    if not requested or requested == "auto":
        return _auto_mode(text)
    return "failure"


def _auto_mode(text: str) -> str:
    lowered = (text or "").lower()
    if not lowered.strip():
        return "failure"
    scores: dict[str, int] = {}
    for mode in _MODE_ORDER:
        scores[mode] = sum(1 for hint in MODE_HINTS.get(mode, ()) if hint.lower() in lowered)
    best_mode = "failure"
    best_score = 0
    for mode in _MODE_ORDER:
        if scores[mode] > best_score:
            best_mode, best_score = mode, scores[mode]
    return best_mode if best_score > 0 else "failure"


def _question(text: str, question: str) -> str:
    if question:
        return question.strip()
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:200]
    return ""


# ---------------------------------------------------------------------------
# 失败归因：证据图 + 前向链 + 溯因 + 最小诊断集
# ---------------------------------------------------------------------------
def _add_observations(graph: EvidenceGraph, text: str, *, source: str = "user") -> list[str]:
    ids: list[str] = []
    for block in split_observations(text):
        ids.append(graph.add_evidence(block, source=source, observation=True, weight=1.0))
    return ids


def _materialize(graph: EvidenceGraph, engine) -> None:
    """把规则事实物化为证据图：假设/支持/解释/矛盾边 + 候选探针。"""

    fact_to_hypothesis: dict[str, str] = {}
    hypothesis_by_category: dict[str, str] = {}
    probes: list[dict[str, Any]] = []

    for fact in engine.facts:
        if fact.polarity > 0 and fact.hypothesis:
            category = fact.category or fact.fact_type
            hypothesis_id = hypothesis_by_category.get(category)
            evidence_ids = engine.evidence_of([fact.fact_id])
            if hypothesis_id is None:
                hypothesis_id = graph.add_hypothesis(
                    fact.hypothesis,
                    category=category,
                    prior=float(fact.prior),
                    meta={"fact_ids": [fact.fact_id], "rule_ids": [fact.rule_id], "values": dict(fact.values)},
                    tags=list(fact.tags),
                )
                hypothesis_by_category[category] = hypothesis_id
            else:
                node = graph.get(hypothesis_id)
                if node is not None:
                    fact_ids = node.meta.setdefault("fact_ids", [])
                    if fact.fact_id not in fact_ids:
                        fact_ids.append(fact.fact_id)
                    rule_ids = node.meta.setdefault("rule_ids", [])
                    if fact.rule_id and fact.rule_id not in rule_ids:
                        rule_ids.append(fact.rule_id)
                    node.prior = max(float(node.prior), float(fact.prior))
            fact_to_hypothesis[fact.fact_id] = hypothesis_id
            for evidence_id in evidence_ids:
                graph.link(evidence_id, hypothesis_id, "supports", weight=float(fact.weight), rule=fact.rule_id)
                graph.link(hypothesis_id, evidence_id, "explains", weight=1.0, rule=fact.rule_id)
            if fact.probe and category:
                probes.append(
                    {
                        "probe_id": f"p{len(probes) + 1}",
                        "action": fact.probe,
                        "category": category,
                        "cost": 1.0,
                    }
                )

    # 矛盾事实：把「反驳来源证据」连到被反驳事实对应的假设上（惩罚在 abduce 层）
    for fact in engine.facts:
        if fact.polarity >= 0:
            continue
        target_fact_id = str(fact.meta.get("target_fact") or "")
        target_hypothesis = fact_to_hypothesis.get(target_fact_id)
        if not target_hypothesis:
            continue
        source_facts = [str(item) for item in (fact.meta.get("contradict_source_facts") or [])]
        for evidence_id in engine.evidence_of(source_facts):
            graph.link(evidence_id, target_hypothesis, "contradicts", weight=float(fact.weight), rule=fact.rule_id)

    # 残差假设：给后验一个「其他未归因原因」的出口，避免单一假设无条件达到 1.0
    _add_residual_hypothesis(graph)

    # 探针去重（按 (category, action) 保序）
    unique_probes: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for probe in probes:
        key = (str(probe["category"]), str(probe["action"]))
        if key in seen:
            continue
        seen.add(key)
        unique_probes.append(probe)
    graph.meta["probes"] = unique_probes


def _add_residual_hypothesis(graph: EvidenceGraph) -> None:
    """补充「其他未归因原因」残差假设（幂等）。"""

    if not graph.hypotheses():
        return
    if any(node.meta.get("residual") for node in graph.hypotheses()):
        return
    graph.add_hypothesis(
        "其他未归因原因（证据不足，需要更多验证）",
        category="unknown",
        prior=0.0,
        meta={"residual": True},
        tags=["residual"],
    )


def _apply_seed(graph: EvidenceGraph, seed: dict[str, Any]) -> None:
    """把 diagnose 快路径结论作为一条弱先验证据接入证据图（带规则 id，可审计）。"""

    category = str(seed.get("category") or "")
    if not category or category == "unknown":
        return
    detail = str(seed.get("detail") or "").strip()
    category_label = CATEGORY_CN.get(category, category)
    evidence_text = detail if category_label in detail else f"{category_label}：{detail}"
    evidence_id = graph.add_evidence(
        f"快速归因（diagnose）：{evidence_text[:220]}",
        source="diagnose",
        weight=0.5,
        meta={"seed": True, "category": category},
    )
    hypothesis_id = next(
        (node.node_id for node in graph.hypotheses() if node.category == category), ""
    )
    if not hypothesis_id:
        hypothesis_id = graph.add_hypothesis(
            evidence_text[:180] or f"{category_label}：快路径归因",
            category=category,
            prior=0.2,
            meta={"seed": True},
            tags=["seed"],
        )
    graph.link(evidence_id, hypothesis_id, "supports", weight=0.6, rule=_RULE_ID_SEED)
    graph.link(hypothesis_id, evidence_id, "explains", weight=1.0, rule=_RULE_ID_SEED)


def _build_evidence_chain(graph: EvidenceGraph, engine) -> list[str]:
    lines: list[str] = []
    for node in graph.hypotheses():
        for edge in graph.edges(dst=node.node_id, relation="supports"):
            lines.append(f"[{edge.src}] --{edge.rule or '证据'}--> [{node.node_id}] {node.text}")
    for fact in engine.facts:
        if fact.values:
            pairs = "、".join(f"{key}={value}" for key, value in sorted(fact.values.items()))
            source = "、".join(f"[{item}]" for item in fact.from_evidence) or "、".join(
                f"[{item}]" for item in fact.from_facts
            )
            lines.append(f"{source} 规则 {fact.rule_id} 提取 {fact.fact_type}（{pairs}）")
        if fact.from_facts:
            lines.append(
                f"[{fact.fact_id}] {fact.rule_id} 派生「{fact.hypothesis or fact.fact_type}」"
                f"（依赖 {', '.join('[' + item + ']' for item in fact.from_facts)}）"
            )
    return _unique(lines)[:200]


def _build_contradictions(graph: EvidenceGraph) -> list[str]:
    lines: list[str] = []
    for node in graph.hypotheses():
        for edge in graph.edges(dst=node.node_id, relation="contradicts"):
            lines.append(f"[{edge.src}] 反驳 [{node.node_id}]（规则 {edge.rule or '证据'}）")
    return _unique(lines)[:50]


def _build_pending_checks(
    ranked: list[dict[str, Any]],
    cover: dict[str, Any],
    probe: dict[str, Any],
) -> list[str]:
    checks: list[str] = []
    action = str(probe.get("action") or "")
    if action:
        checks.append(
            f"执行探针验证「{probe.get('target_category') or '目标类别'}」：{action}"
            f"（期望信息增益 {float(probe.get('expected_information_gain') or 0.0):.3f}）"
        )
    uncovered = [str(item) for item in (cover.get("uncovered_observations") or [])]
    if uncovered:
        checks.append(f"补充证据解释未覆盖观测：{'、'.join(uncovered)}（当前无法形成完整诊断）")
    if ranked:
        top = ranked[0]
        if top.get("contradict"):
            checks.append(
                f"复核反驳证据 {'、'.join(str(item) for item in top['contradict'])} 的真实性"
                "（可能来自已修复环境或不同运行条件）"
            )
        if float(top.get("posterior") or 0.0) < 0.5:
            checks.append(
                f"当前最高后验 {float(top['posterior']):.2f} < 0.5：补充独立证据或换更精确的复现环境"
            )
    else:
        checks.append("补充完整错误输出/复现命令后重新推理（当前未命中任何规则）")
    if cover.get("truncated"):
        checks.append("最小诊断集枚举达到组合上限：结果可能不完整，可缩小候选假设范围再算")
    return _unique(checks)[:10]


def _failure_result(
    text: str,
    *,
    mode: str = "failure",
    question: str = "",
    rules: Sequence[Rule] | None = None,
    category_seed: dict[str, Any] | None = None,
    source: str = "user",
) -> ReasoningResult:
    """通用推理流水线：观测→前向链→证据图→溯因→最小诊断集→探针→渲染。"""

    graph = EvidenceGraph()
    _add_observations(graph, text, source=source)
    observations = [{"id": node.node_id, "text": node.text} for node in graph.evidence()]
    engine = RuleEngine(list(rules) if rules is not None else default_rules()).run(observations)
    _materialize(graph, engine)
    if category_seed:
        _apply_seed(graph, category_seed)
        _add_residual_hypothesis(graph)

    ranked = rank_hypotheses(graph)
    # 为上层（CLI/MCP/evaluate）补充 claim/explanation 兼容字段：claim=假设正文，
    # explanation=类别标签+触发规则（全部来自已有字段，不引入新事实）。
    for row in ranked:
        category_label = CATEGORY_CN.get(str(row["category"]), str(row["category"]))
        rules_text = "、".join(str(item) for item in row["rule_ids"]) or "（无）"
        row["claim"] = str(row["text"])
        row["explanation"] = f"{category_label}（{row['category']}）；规则：{rules_text}"
    cover = cover_details(graph)
    probe = next_probe(graph, ranked)

    conclusions: list[dict[str, Any]] = []
    for index, row in enumerate(ranked[:3]):
        conclusions.append(
            {
                "kind": "root_cause" if index == 0 else "alternative",
                "hyp_id": row["hyp_id"],
                "text": row["text"],
                "category": row["category"],
                "posterior": row["posterior"],
                "support": list(row["support"]),
                "contradict": list(row["contradict"]),
                "rule_ids": list(row["rule_ids"]),
            }
        )
    if cover.get("truncated"):
        conclusions.append(
            {
                "kind": "diagnosis_note",
                "text": "最小诊断集枚举达到组合上限，结果可能不完整",
            }
        )

    category = str(ranked[0]["category"]) if ranked else "unknown"
    confidence = float(ranked[0]["posterior"]) if ranked else 0.0
    result = ReasoningResultView(
        question=_question(text, question),
        mode=mode,
        category=category,
        hypotheses=ranked,
        conclusions=conclusions,
        minimal_diagnoses=[list(item) for item in (cover.get("minimal") or [])],
        evidence_chain=_build_evidence_chain(graph, engine),
        contradictions=_build_contradictions(graph),
        pending_checks=_build_pending_checks(ranked, cover, probe),
        next_probe=probe,
        confidence=round(confidence, 6),
        rules_fired=list(engine.rules_fired),
        trace=[dict(item) for item in engine.trace[:200]],
        elapsed_ms=0,
    )
    result.text = render_reasoning(result)
    return result


# ---------------------------------------------------------------------------
# analyze_text：按模式分派
# ---------------------------------------------------------------------------
def analyze_text(
    text: str | dict[str, Any],
    kind: str = "auto",
    *,
    question: str = "",
    rules: Sequence[Rule] | None = None,
    mode: str = "",
) -> ReasoningResult:
    """对文本（或结构化 dict）做确定性推理；返回 ReasoningResult。

    kind：auto/failure/decision/spec/risk/impact；auto 按关键词打分选择，
    全部不命中时按 failure 处理。`mode=` 是 `kind=` 的兼容别名（CLI/MCP 用），
    两者同时给出时 `mode` 优先。
    """

    if mode:
        kind = mode
    if isinstance(text, dict):
        resolved = _resolve_mode("", kind)
        if resolved == "decision":
            return _decision_result("", question=question, payload=text)
        if resolved == "spec":
            return _spec_result(text, question=question)
        payload_text = "\n".join(
            str(value) for value in text.values() if isinstance(value, (str, int, float))
        )
        return _failure_result(
            payload_text, mode=resolved if resolved != "auto" else "failure", question=question
        )

    raw = str(text or "")
    resolved = _resolve_mode(raw, kind)
    if resolved == "decision":
        return _decision_result(raw, question=question)
    if resolved == "spec":
        return _spec_result(raw, question=question)
    if resolved == "risk":
        return _failure_result(raw, mode="risk", question=question, rules=PLANNING_RULES)
    if resolved == "impact":
        return _impact_result(raw, question=question)
    return _failure_result(raw, mode="failure", question=question, rules=rules)


# ---------------------------------------------------------------------------
# analyze_gate：门禁报告归因（diagnose 快路径作为弱先验证据）
# ---------------------------------------------------------------------------
def _gate_payload_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    reason = str(payload.get("reason") or payload.get("detail") or "")
    if reason:
        parts.append(reason)
    for item in payload.get("failed_checks") or []:
        parts.append(str(item))
    attribution = payload.get("attribution")
    if isinstance(attribution, dict):
        if attribution.get("detail"):
            parts.append(str(attribution["detail"]))
        for item in attribution.get("evidence") or []:
            parts.append(str(item))
        if attribution.get("category"):
            parts.append(f"归因类别：{attribution['category']}")
        for item in attribution.get("files") or []:
            parts.append(f"归因文件：{item}")
    for key in ("attribution_files", "attribution_modules"):
        for item in payload.get(key) or []:
            parts.append(f"{key}: {item}")
    for check in payload.get("checks") or []:
        if not isinstance(check, dict):
            continue
        status = str(check.get("status") or "").lower()
        if check.get("skipped") or check.get("passed") is True or status in ("passed", "ok", "success", "skipped"):
            continue
        name = str(check.get("name") or "check")
        detail = str(check.get("detail") or "")
        data = check.get("data") if isinstance(check.get("data"), dict) else {}
        block = [f"## 检查 {name} 失败", detail]
        if data.get("stderr"):
            block.append(str(data["stderr"]))
        if data.get("stdout"):
            block.append(str(data["stdout"]))
        parts.append("\n".join(item for item in block if item))
    return "\n\n".join(part for part in parts if part)


def analyze_gate(gate_payload: dict[str, Any]) -> ReasoningResult:
    """从 guard 门禁报告/摘要归因（接受原始 report 或 GateSummary dict）。"""

    if not isinstance(gate_payload, dict):
        return _failure_result(str(gate_payload or ""), mode="failure", question="门禁失败归因")
    text = _gate_payload_text(gate_payload)
    kind = str(gate_payload.get("kind") or "milestone")
    question = f"门禁失败归因（{kind}）"
    seed: dict[str, Any] | None = None
    try:
        diagnosis = diagnose_gate(gate_payload)
        if diagnosis.category and diagnosis.category != "unknown":
            seed = {
                "category": diagnosis.category,
                "detail": diagnosis.detail,
                "confidence": diagnosis.confidence,
            }
    except Exception:  # noqa: BLE001 - diagnose 是可选快路径，失败不影响通用推理
        seed = None
    result = _failure_result(text, mode="failure", question=question, category_seed=seed)
    if seed is None:
        result.pending_checks = _unique(
            ["diagnose 快路径未能给出类别：补充门禁原始 report.json 后重试"] + result.pending_checks
        )[:10]
    elif all(rule_id == _RULE_ID_SEED for rule_id in result.rules_fired):
        result.pending_checks = _unique(
            ["快路径仅给出类别、缺少规则证据：补充门禁 checks/stdout/stderr 后复跑推理"]
            + result.pending_checks
        )[:10]
    return result


# ---------------------------------------------------------------------------
# decision 模式：从文本解析选项/准则/权重后调用 decide.rank_options
# ---------------------------------------------------------------------------
_OPTION_LINE_RE = re.compile(
    r"^[ \t]*(?:选项|方案|option)[ \t]*(?P<name>[A-Za-z0-9\u4e00-\u9fff_\-]{1,20})"
    r"[ \t]*[:：][ \t]*(?P<body>.*)$",
    re.MULTILINE | re.IGNORECASE,
)
_PAIR_RE = re.compile(r"(?P<key>[A-Za-z\u4e00-\u9fff_]{1,12})\s*[=:：]\s*(?P<value>-?\d+(?:\.\d+)?)")
_WEIGHT_LINE_RE = re.compile(r"(?:权重|weights?)[ \t]*[:：=][ \t]*(?P<body>[^\n]+)", re.IGNORECASE)
_DIRECTION_RE = re.compile(
    r"(?P<key>[A-Za-z\u4e00-\u9fff_]{1,12})[ \t]*(?:\(|（)?[ \t]*"
    r"(?P<direction>min|max|越小越好|越大越好|越低越好|越高越好|最小化|最大化)[ \t]*(?:\)|）)?",
    re.IGNORECASE,
)
_MIN_DIRECTIONS = {"min", "越小越好", "越低越好", "最小化"}


def _parse_decision_text(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, float]]:
    options: list[dict[str, Any]] = []
    names: set[str] = set()
    for match in _OPTION_LINE_RE.finditer(text or ""):
        name = match.group("name").strip()
        if not name or name in names:
            continue
        scores = {
            pair.group("key").strip(): float(pair.group("value"))
            for pair in _PAIR_RE.finditer(match.group("body") or "")
        }
        if not scores:  # 「方案选择：」这种标题行不是选项
            continue
        names.add(name)
        options.append({"name": name, "scores": scores})
    if len(options) < 2:
        return options, [], {}

    criteria_names: list[str] = []
    for option in options:
        for key in option["scores"]:
            if key not in criteria_names:
                criteria_names.append(key)
    directions: dict[str, str] = {}
    for match in _DIRECTION_RE.finditer(text or ""):
        key = match.group("key").strip()
        direction = match.group("direction").strip().lower()
        if key in criteria_names:
            directions[key] = direction
    criteria = [
        {
            "name": key,
            "direction": "min" if directions.get(key) in _MIN_DIRECTIONS else "max",
            "weight": 1.0,
        }
        for key in criteria_names
    ]
    weights: dict[str, float] = {}
    weight_line = _WEIGHT_LINE_RE.search(text or "")
    if weight_line:
        for pair in _PAIR_RE.finditer(weight_line.group("body") or ""):
            weights[pair.group("key").strip()] = float(pair.group("value"))
    return options, criteria, weights


def _decision_result(
    text: str,
    *,
    question: str = "",
    payload: dict[str, Any] | None = None,
) -> ReasoningResult:
    if isinstance(payload, dict):
        options = payload.get("options") or []
        criteria = payload.get("criteria") or None
        weights = payload.get("weights") or None
        parsed_text = ""
        # 便利写法：`scores={"A": {"cost": 9, "risk": 2}, "B": {...}}` ——
        # 这是最直觉的形状，但引擎只认"分数写在每个 option 里"。旧实现**静默忽略**它，
        # 于是照样从零分数产出一个看似确定的决策（第 46 轮实测）。这里合并进去。
        extra_scores = payload.get("scores")
        if isinstance(extra_scores, dict) and options:
            merged: list[Any] = []
            for index, item in enumerate(options):
                name = item if isinstance(item, str) else (
                    str(item.get("name") or item.get("option") or item.get("id") or "")
                    if isinstance(item, dict) else ""
                )
                table = extra_scores.get(name)
                if isinstance(table, dict) and isinstance(item, dict):
                    merged.append({**{k: v for k, v in table.items()},
                                   **{k: v for k, v in item.items() if k not in table}})
                elif isinstance(table, dict):
                    merged.append({"name": name or f"option{index + 1}", **table})
                else:
                    merged.append(item)
            options = merged
    else:
        options, criteria, weights = _parse_decision_text(text)
        parsed_text = text
    if len(options) < 2:
        result = ReasoningResultView(
            question=_question(parsed_text, question),
            mode="decision",
            category="unknown",
            conclusions=[
                {
                    "kind": "decision_error",
                    "text": "无法从文本解析出至少两个带评分的选项"
                    "（格式示例：'选项A：成本=8，速度=6'）",
                }
            ],
            pending_checks=["按 '选项A：成本=8，速度=6'、'权重：成本=0.6，速度=0.4' 的格式补充输入"],
            confidence=0.0,
            elapsed_ms=0,
        )
        result.text = render_reasoning(result)
        return result

    # **没有任何评分**时必须失败：否则所有选项的加权和都是 0，只剩 TOPSIS 的默认 0.5，
    # 引擎仍会按输入顺序宣布"选择第一个、稳健=是"——等于凭空气给确定性建议（第 46 轮实测）。
    scored = 0
    for item in options:
        if isinstance(item, Mapping):
            nested = item.get("scores")
            if isinstance(nested, Mapping) and nested:
                scored += 1
                continue
            if any(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for key, value in item.items()
                if key not in {"name", "option", "id", "meta", "note", "desc", "description"}
            ):
                scored += 1
    if scored == 0:
        result = ReasoningResultView(
            question=_question(parsed_text, question),
            mode="decision",
            category="unknown",
            conclusions=[
                {
                    "kind": "decision_error",
                    "text": "决策需要每个选项的评分，但收到的选项里没有任何数值分数"
                    "（不能凭选项名排出优劣）",
                }
            ],
            pending_checks=[
                '把分数写进选项：{"options":[{"name":"A","cost":9,"risk":2},'
                '{"name":"B","cost":4,"risk":8}],"criteria":["cost","risk"],'
                '"weights":{"cost":0.7,"risk":0.3}}',
                "或先用 params.scores={'A':{'cost':9}} 这种写法（会自动合并进选项）",
            ],
            confidence=0.0,
            elapsed_ms=0,
        )
        result.text = render_reasoning(result)
        return result

    decision = rank_options(options, criteria, weights=weights or None)
    conclusion = {"kind": "decision", **decision.to_dict()}
    ranking = [
        {
            "option": item["option"],
            "rank": item["rank"],
            "combined": item["combined"],
            "dominated_by": list(item.get("dominated_by") or []),
        }
        for item in decision.options
    ]
    conclusion["ranking"] = ranking
    winner_combined = 0.0
    for item in decision.options:
        if item["option"] == decision.winner:
            winner_combined = float(item["combined"])
            break
    evidence_chain = [
        f"输入解析：{len(options)} 个选项 × {len(decision.criteria)} 个准则"
        + (f"；权重覆盖：{len(weights)} 项" if weights else "")
    ]
    for criterion in decision.criteria:
        evidence_chain.append(
            f"准则 {criterion['criterion']}（{criterion['direction']}，"
            f"归一权重 {criterion['normalized_weight']:.3f}）"
        )
    result = ReasoningResultView(
        question=_question(parsed_text, question),
        mode="decision",
        category="decision",
        hypotheses=[],
        conclusions=[conclusion],
        evidence_chain=evidence_chain,
        pending_checks=[] if decision.robust else ["结论不稳健：补充更可靠的数据或调整准则权重后复核"],
        confidence=round(winner_combined, 6),
        elapsed_ms=0,
    )
    result.text = render_reasoning(result)
    return result


# ---------------------------------------------------------------------------
# spec 模式：规约体检
# ---------------------------------------------------------------------------
_AMBIGUOUS_TERMS = (
    "尽快",
    "适当",
    "尽量",
    "友好",
    "差不多",
    "若干",
    "必要时",
    "灵活",
    "高效",
    "稳定",
    "快速",
    "合理",
    "等等",
    "比较好",
)
_VAGUE_QUANTIFIERS = ("多个", "一些", "大量", "少量", "较快", "较多", "较少", "部分")
_CONFLICT_PAIRS = (
    ("仅标准库", "允许第三方"),
    ("禁止第三方依赖", "第三方依赖"),
    ("离线", "联网"),
    ("单文件", "多文件"),
    ("同步", "异步"),
    ("零依赖", "需要安装"),
)
_VERIFIABLE_TERMS = (
    "通过",
    "可用",
    "正确",
    "成功",
    "一致",
    "等于",
    "小于",
    "大于",
    "≤",
    "≥",
    "返回",
    "输出",
    "命令",
    "测试",
    "断言",
    "文件",
    "可执行",
    "验证",
)
_LABEL_RES = {
    "goal": re.compile(r"^(?:目标|goal)[ \t]*[:：][ \t]*(?P<value>.+)$", re.MULTILINE | re.IGNORECASE),
    "expected": re.compile(
        r"^(?:预期结果|expected_result|预期)[ \t]*[:：][ \t]*(?P<value>.+)$",
        re.MULTILINE | re.IGNORECASE,
    ),
    "constraints": re.compile(
        r"^(?:硬约束|约束|constraints?|限制)[ \t]*[:：][ \t]*(?P<value>.+)$",
        re.MULTILINE | re.IGNORECASE,
    ),
    "success": re.compile(
        r"^(?:成功标准|验收标准|success_criteria|acceptance|验收)[ \t]*[:：][ \t]*(?P<value>.+)$",
        re.MULTILINE | re.IGNORECASE,
    ),
    "scope_out": re.compile(
        r"^(?:范围外|不做|scope_out|范围之外)[ \t]*[:：][ \t]*(?P<value>.+)$",
        re.MULTILINE | re.IGNORECASE,
    ),
    "scope_in": re.compile(
        r"^(?:范围内|范围|scope_in)[ \t]*[:：][ \t]*(?P<value>.+)$", re.MULTILINE | re.IGNORECASE
    ),
}


def _split_items(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[；;、,，]", str(value or "")) if item.strip()]


def _spec_inputs(spec: str | dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """把 str/dict 规约归一成 (原文, 字段 dict)。"""

    raw = ""
    fields: dict[str, Any] = {
        "goal": "",
        "expected": "",
        "constraints": [],
        "success": [],
        "acceptance": [],
        "scope_in": [],
        "scope_out": [],
        "assumptions": [],
    }
    if isinstance(spec, dict):
        fields["goal"] = str(spec.get("goal") or "")
        fields["expected"] = str(spec.get("expected_result") or "")
        for key in ("hard_constraints", "constraints"):
            if spec.get(key):
                fields["constraints"] = [str(item) for item in spec[key]]
                break
        for key in ("success_criteria", "acceptance"):
            if spec.get(key):
                fields["success"].extend(str(item) for item in spec[key])
        fields["scope_in"] = [str(item) for item in (spec.get("scope_in") or [])]
        fields["scope_out"] = [str(item) for item in (spec.get("scope_out") or [])]
        fields["assumptions"] = [str(item) for item in (spec.get("assumptions") or [])]
        # 扫描文本 = 原文（若有）+ 全部结构化字段，保证模糊词/冲突检测覆盖完整
        parts = [str(spec.get("text") or ""), fields["goal"], fields["expected"]]
        parts.extend(fields["constraints"])
        parts.extend(fields["success"])
        parts.extend(fields["acceptance"])
        parts.extend(fields["scope_in"])
        parts.extend(fields["scope_out"])
        raw = "\n".join(part for part in parts if part)
        return raw, fields

    raw = str(spec or "")
    for name, regex in _LABEL_RES.items():
        match = regex.search(raw)
        if not match:
            continue
        value = match.group("value").strip()
        if name in ("goal", "expected"):
            fields[name] = value
        elif name in ("constraints", "success", "scope_in", "scope_out"):
            fields[name].extend(_split_items(value))
    # 没有标签时：把整段当目标文本（仍可扫描模糊词/冲突）
    if not fields["goal"] and not fields["constraints"] and not fields["success"]:
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if lines:
            fields["goal"] = lines[0][:200]
    return raw, fields


def _positive_occurrence(text: str, phrase: str) -> bool:
    """phrase 在 text 中出现且前面 8 字内没有否定词（避免把「禁止第三方」当冲突）。"""

    start = 0
    negations = ("禁止", "不要", "无需", "不需要", "没有", "避免", "不得", "不能")
    while True:
        index = text.find(phrase, start)
        if index < 0:
            return False
        window = text[max(0, index - 8) : index]
        if not any(negation in window for negation in negations):
            return True
        start = index + len(phrase)


def _finding(
    rule_id: str,
    severity: str,
    dimension: str,
    quote: str,
    suggestion: str,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "severity": severity,
        "dimension": dimension,
        "quote": quote.strip(),
        "suggestion": suggestion.strip(),
    }


def critique_spec(spec: str | dict[str, Any]) -> dict[str, Any]:
    """规约体检：返回 {ok, score, findings, stats, summary, text}（确定性）。"""

    raw, fields = _spec_inputs(spec)
    findings: list[dict[str, Any]] = []
    if not raw.strip() and not any(fields.values()):
        findings.append(
            _finding("spec.empty", "高", "purpose", "", "补充目标、验收标准与硬约束后再冻结规格。")
        )

    if not str(fields.get("goal") or "").strip():
        findings.append(
            _finding("spec.goal_missing", "高", "purpose", "", "写明目标（要交付什么、给谁用）。")
        )
    success_items = [str(item) for item in (fields.get("success") or [])]
    acceptance_items = [str(item) for item in (fields.get("acceptance") or [])]
    if not success_items and not acceptance_items:
        findings.append(
            _finding(
                "spec.acceptance_missing",
                "高",
                "success",
                "",
                "补充可执行验收标准（命令/断言/阈值），否则无法判定完成。",
            )
        )
    constraints = [str(item) for item in (fields.get("constraints") or [])]
    if not constraints:
        findings.append(
            _finding("spec.constraint_missing", "中", "constraints", "", "补充硬约束（依赖、平台、性能、禁止项）。")
        )
    if not fields.get("scope_in") and not fields.get("scope_out"):
        findings.append(
            _finding("spec.scope_missing", "低", "scope", "", "补充范围外事项，防止需求蔓延。")
        )

    # 模糊词 / 模糊量词（按出现顺序，最多各 4 条）
    ambiguous_count = 0
    for term in _AMBIGUOUS_TERMS:
        if ambiguous_count >= 4:
            break
        index = raw.find(term)
        if index < 0:
            continue
        line = _line_at(raw, index)
        findings.append(
            _finding(
                "spec.ambiguous_term",
                "中",
                "constraints",
                line,
                f"把「{term}」替换为可测阈值（数量/时间/精度/明确命令）。",
            )
        )
        ambiguous_count += 1
    vague_count = 0
    for term in _VAGUE_QUANTIFIERS:
        if vague_count >= 3:
            break
        index = raw.find(term)
        if index < 0:
            continue
        findings.append(
            _finding(
                "spec.vague_quantifier",
                "中",
                "success",
                _line_at(raw, index),
                f"「{term}」缺少数量口径：给出具体数量/范围。",
            )
        )
        vague_count += 1

    # 不可测验收项
    for item in success_items[:8]:
        has_digit = bool(re.search(r"\d", item))
        has_verifiable = any(term in item for term in _VERIFIABLE_TERMS)
        if not has_digit and not has_verifiable:
            findings.append(
                _finding(
                    "spec.untestable_acceptance",
                    "中",
                    "success",
                    item,
                    "写成可执行判定（命令/断言/阈值），例如「pytest 全绿」或「add 返回 3」。",
                )
            )

    # 约束冲突（正出现，排除否定语境）
    for left, right in _CONFLICT_PAIRS:
        if _positive_occurrence(raw, left) and _positive_occurrence(raw, right):
            findings.append(
                _finding(
                    "spec.constraint_conflict",
                    "高",
                    "constraints",
                    f"{left} ↔ {right}",
                    "两条约束互斥：确认优先级或拆成可选方案。",
                )
            )
            break

    stats = {
        "high": sum(1 for item in findings if item["severity"] == "高"),
        "medium": sum(1 for item in findings if item["severity"] == "中"),
        "low": sum(1 for item in findings if item["severity"] == "低"),
    }
    score = max(0, min(100, 100 - 15 * stats["high"] - 8 * stats["medium"] - 3 * stats["low"]))
    ok = stats["high"] == 0
    summary = (
        f"共 {len(findings)} 条发现（高 {stats['high']} / 中 {stats['medium']} / 低 {stats['low']}），"
        f"规约可执行性评分 {score}/100。"
    )
    result = {
        "ok": bool(ok),
        "score": score,
        "findings": findings,
        "stats": stats,
        "summary": summary,
    }
    result["text"] = _critique_markdown(result)
    return result


def _line_at(text: str, index: int) -> str:
    start = text.rfind("\n", 0, index) + 1
    end = text.find("\n", index)
    if end < 0:
        end = len(text)
    return text[start:end].strip()[:120]


def _critique_markdown(result: dict[str, Any]) -> str:
    lines = ["# 规约体检", result.get("summary", "")]
    findings = result.get("findings") or []
    if not findings:
        lines.append("\n（未发现问题）")
    else:
        lines.append("\n## 发现")
        for item in findings:
            lines.append(
                f"- [{item['severity']}] {item['dimension']}（[{item['rule_id']}]）"
                f"：{item['quote'] or '（无引文）'} → {item['suggestion']}"
            )
    return "\n".join(lines)


def _spec_result(spec: str | dict[str, Any], *, question: str = "") -> ReasoningResult:
    critique = critique_spec(spec)
    conclusions: list[dict[str, Any]] = [
        {
            "kind": "spec_summary",
            "ok": critique["ok"],
            "score": critique["score"],
            "summary": critique["summary"],
        }
    ]
    for finding in critique["findings"][:20]:
        conclusions.append({"kind": "spec_finding", **finding})
    raw = str(spec.get("text") or "") if isinstance(spec, dict) else str(spec or "")
    evidence_chain = [
        f"[{finding['rule_id']}] {finding['quote'] or finding['suggestion']}"
        for finding in critique["findings"][:20]
    ]
    pending: list[str] = []
    if not critique["ok"]:
        pending.append("先补齐高严重度规格缺口，再冻结规格（spec）")
    pending.extend(
        [f"补充：{finding['suggestion']}" for finding in critique["findings"] if finding["severity"] == "高"][:5]
    )
    result = ReasoningResultView(
        question=_question(raw, question),
        mode="spec",
        category="spec",
        hypotheses=[],
        conclusions=conclusions,
        evidence_chain=evidence_chain,
        pending_checks=_unique(pending)[:10],
        confidence=round(critique["score"] / 100.0, 6),
        elapsed_ms=0,
    )
    result.text = render_reasoning(result)
    return result


# ---------------------------------------------------------------------------
# impact 模式：文本级影响提示（精确影响面由 AST/import 图模块提供）
# ---------------------------------------------------------------------------
_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.\-]+[/\\])+[A-Za-z0-9_.\-]+\.[A-Za-z0-9]{1,6}")


def _impact_result(text: str, *, question: str = "") -> ReasoningResult:
    changed: list[str] = []
    for match in _PATH_RE.finditer(text or ""):
        path = match.group(0).replace("\\", "/")
        if path not in changed:
            changed.append(path)
    changed = changed[:10]
    result = ReasoningResultView(
        question=_question(text, question),
        mode="impact",
        category="impact",
        conclusions=[
            {
                "kind": "impact_hint",
                "changed_files": changed,
                "note": "文本级影响提示；精确影响面（调用方/测试/入口/环）需用 AST/导入图分析",
            }
        ],
        evidence_chain=[f"从文本识别到改动文件：{path}" for path in changed],
        pending_checks=["运行 AST 影响面分析，确认受影响文件/符号/测试/入口"],
        confidence=0.0 if not changed else 0.3,
        elapsed_ms=0,
    )
    result.text = render_reasoning(result)
    return result


# ---------------------------------------------------------------------------
# risk 模式：FMEA 风险登记
# ---------------------------------------------------------------------------
_RISK_TITLE_WORDS = ("重构", "迁移", "升级", "重写", "全面", "删除", "替换")
_KNOWN_TASK_KINDS = ("write_source", "write_test", "write_doc", "write_entry", "verify", "fix", "custom")


def _plan_tasks(plan: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    if isinstance(plan, list):
        raw_items: list[Any] = plan
    elif isinstance(plan, dict):
        raw_items = list(plan.get("tasks") or [])
        if not raw_items and plan.get("layers"):
            for layer_index, layer in enumerate(plan.get("layers") or []):
                for entry in layer or []:
                    if isinstance(entry, dict):
                        raw_items.append(entry)
                    elif isinstance(entry, str):
                        raw_items.append({"task_id": entry, "files": [entry], "layer": layer_index})
    else:
        raw_items = []
    tasks: list[dict[str, Any]] = []
    for index, item in enumerate(raw_items):
        if isinstance(item, str):
            item = {"task_id": item}
        if not isinstance(item, dict):
            continue
        tasks.append(item)
    return tasks


def risk_register(plan: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    """FMEA 式风险登记：RPN = severity × occurrence × detection（1–10 整数标尺）。"""

    tasks = _plan_tasks(plan)
    risks: list[dict[str, Any]] = []

    def add(
        scope: str,
        kind: str,
        description: str,
        severity: int,
        occurrence: int,
        detection: int,
        mitigation: str,
        rule_id: str,
    ) -> None:
        severity = max(1, min(10, int(severity)))
        occurrence = max(1, min(10, int(occurrence)))
        detection = max(1, min(10, int(detection)))
        risks.append(
            {
                "scope": scope,
                "kind": kind,
                "description": description,
                "severity": severity,
                "occurrence": occurrence,
                "detection": detection,
                "rpn": severity * occurrence * detection,
                "mitigation": mitigation,
                "rule_id": rule_id,
            }
        )

    if not tasks:
        add(
            "plan",
            "empty_plan",
            "计划为空：没有任何任务可执行/验收",
            9,
            8,
            7,
            "先输出任务 DAG（任务 id/文件/依赖/验收）再执行",
            "risk.empty_plan",
        )
        return RiskRegister(_finalize_risks(risks))

    has_tests = False
    acceptance_any = False
    owners: dict[str, list[str]] = {}
    for index, task in enumerate(tasks):
        task_id = str(task.get("task_id") or task.get("id") or f"task{index + 1}")
        title = str(task.get("title") or "")
        files = [str(item) for item in (task.get("files") or [])]
        acceptance = [str(item) for item in (task.get("acceptance") or [])]
        kind = str(task.get("kind") or "")
        depends = [str(item) for item in (task.get("depends_on") or [])]
        for path in files:
            owners.setdefault(path, []).append(task_id)
        if any(("test" in path.lower() or "测试" in title or kind == "write_test") for path in files) or any(
            "test" in str(item).lower() or "测试" in str(item) for item in acceptance
        ):
            has_tests = True
        if acceptance:
            acceptance_any = True
        if not acceptance:
            add(
                f"task:{task_id}",
                "missing_acceptance",
                f"任务 {task_id} 没有验收条件（无法判定完成）",
                6,
                5,
                6,
                "为任务补可执行验收（命令/断言/产物路径）",
                "risk.task_no_acceptance",
            )
        if not files:
            add(
                f"task:{task_id}",
                "no_files",
                f"任务 {task_id} 未声明产出文件（无法映射/验证）",
                5,
                6,
                6,
                "声明产出文件，或标记为只读分析任务并给出证据",
                "risk.task_no_files",
            )
        elif len(files) > 3:
            add(
                f"task:{task_id}",
                "too_many_files",
                f"任务 {task_id} 一次改 {len(files)} 个文件（改动面过大）",
                5,
                5,
                5,
                "拆成多个单文件任务，逐层过门禁",
                "risk.task_many_files",
            )
        if kind and kind not in _KNOWN_TASK_KINDS:
            add(
                f"task:{task_id}",
                "unknown_kind",
                f"任务 {task_id} 的 kind={kind} 未登记（执行策略不确定）",
                4,
                5,
                7,
                "登记任务种类或改用受支持的 kind",
                "risk.task_unknown_kind",
            )
        if any(word in title for word in _RISK_TITLE_WORDS):
            add(
                f"task:{task_id}",
                "high_impact_change",
                f"任务 {task_id} 标题含高风险改动词：{title}",
                7,
                4,
                5,
                "分阶段实施并保留回滚点，改动后全量跑门禁",
                "risk.task_high_impact",
            )
        if depends == [] and index > 0:
            add(
                f"task:{task_id}",
                "unlinked_task",
                f"任务 {task_id} 未声明依赖（可能与其它任务并行冲突）",
                3,
                5,
                6,
                "补依赖关系或声明可并行（文件不相交）",
                "risk.task_no_dependency",
            )

    if not has_tests:
        add(
            "plan",
            "no_tests",
            "计划中没有测试/验收任务（质量无法验证）",
            8,
            6,
            7,
            "增加 write_test + verify 任务并纳入门禁",
            "risk.plan_no_tests",
        )
    if not acceptance_any:
        add(
            "plan",
            "no_acceptance",
            "所有任务都没有验收条件（整体无法验收）",
            7,
            6,
            6,
            "先补验收标准，再开始实现",
            "risk.plan_no_acceptance",
        )
    if len(tasks) > 12:
        add(
            "plan",
            "too_many_tasks",
            f"任务数 {len(tasks)} 超过单轮可控上限（12）",
            4,
            7,
            6,
            "拆里程碑分批执行，每层过门禁",
            "risk.plan_too_many_tasks",
        )
    cycle = _find_cycle(tasks)
    if cycle:
        add(
            "plan",
            "dependency_cycle",
            "任务依赖存在环：" + " → ".join(cycle),
            8,
            6,
            6,
            "打断环（引入中间任务或去掉反向依赖）",
            "risk.plan_cycle",
        )
    duplicated = [
        (path, sorted(owner_ids)) for path, owner_ids in owners.items() if len(owner_ids) > 1
    ]
    for path, owner_ids in sorted(duplicated)[:5]:
        add(
            "plan",
            "duplicate_file_owner",
            f"文件 {path} 被多个任务占用：{', '.join(owner_ids)}",
            5,
            6,
            4,
            "一个文件只归属一个任务，避免并发写入冲突",
            "risk.plan_duplicate_file",
        )
    return RiskRegister(_finalize_risks(risks))


def _find_cycle(tasks: list[dict[str, Any]]) -> list[str]:
    """确定性找第一个依赖环（DFS，按任务 id 排序），找不到返回 []。"""

    graph: dict[str, list[str]] = {}
    for index, task in enumerate(tasks):
        task_id = str(task.get("task_id") or task.get("id") or f"task{index + 1}")
        graph[task_id] = [str(item) for item in (task.get("depends_on") or []) if str(item)]
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> list[str]:
        state[node] = 1
        stack.append(node)
        for neighbor in sorted(graph.get(node, [])):
            if neighbor not in graph:
                continue
            if state.get(neighbor) == 1:
                start = stack.index(neighbor)
                return stack[start:] + [neighbor]
            if state.get(neighbor, 0) == 0:
                found = visit(neighbor)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return []

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            found = visit(node)
            if found:
                return found
    return []


def _finalize_risks(risks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(risks, key=lambda item: (-int(item["rpn"]), str(item["rule_id"]), str(item["scope"])))
    result: list[dict[str, Any]] = []
    for index, item in enumerate(ordered[:20]):
        entry = {"risk_id": f"R{index + 1}"}
        entry.update(item)
        result.append(entry)
    return result


def _risk_markdown(items: list[dict[str, Any]]) -> str:
    """把风险登记渲染成中文 markdown（只复述条目字段，不新增风险）。"""

    lines = ["# 风险登记（FMEA：RPN = severity × occurrence × detection）"]
    if not items:
        lines.append("（未识别到风险）")
        return "\n".join(lines)
    for item in items:
        lines.append(
            f"- {item.get('risk_id')}｜RPN {item.get('rpn')}"
            f"（{item.get('severity')}×{item.get('occurrence')}×{item.get('detection')}）"
            f"｜{item.get('scope')}｜{item.get('description')}"
            f" → {item.get('mitigation')}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _unique(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(item) for item in items if str(item)))
