"""下一步探针：用期望信息增益（EIG）选择最能区分假设的验证动作。

OWNED BY teammate: knowledge（reason 包）。模型：

- 先验 = `rank_hypotheses` 的后验分布；
- 候选探针来自 `graph.meta["probes"]`（由规则/分析器写入，含 `probe_id`/`action`/
  `category`/`cost`）；探针用于验证某一类假设；
- 简单似然模型：若假设类别与探针目标类别一致，验证「确认」的概率 0.9，否则 0.1；
- `P(confirm) = Σ_h prior_h · l_h`；
  后验（confirm/refute）∝ prior_h · l_h（或 prior_h · (1-l_h)）；
- `EIG = H(先验) - [P(confirm)·H(后验|confirm) + P(refute)·H(后验|refute)]`；
- 选择 EIG 最大的探针（并列按 probe_id 字典序），返回动作、增益、区分对象与理由。

没有假设/没有候选探针/增益为 0 时返回空动作 + 明确原因（不编造探针）。
"""

from __future__ import annotations

import math
from typing import Any

from .abduce import rank_hypotheses
from .evidence import EvidenceGraph

__all__ = ["next_probe", "entropy"]

_CONFIRM_LIKELIHOOD = 0.9
_OTHER_LIKELIHOOD = 0.1


def entropy(probabilities: list[float]) -> float:
    """香农熵（以 2 为底，确定性；空分布返回 0）。"""

    total = 0.0
    for probability in probabilities:
        value = float(probability)
        if value > 0.0:
            total -= value * math.log2(value)
    return total


def _normalize(weights: list[float]) -> list[float]:
    total = sum(weights)
    if total <= 0:
        return []
    return [value / total for value in weights]


def next_probe(
    graph: EvidenceGraph,
    ranked: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """返回建议的下一个验证动作（含期望信息增益与区分对象）。"""

    rows = ranked if ranked is not None else rank_hypotheses(graph)
    if not rows:
        return {
            "probe_id": "",
            "action": "",
            "target_category": "",
            "expected_information_gain": 0.0,
            "p_confirm": 0.0,
            "discriminates": [],
            "why": "没有候选假设，无法设计区分性探针",
        }

    priors = {str(row["hyp_id"]): float(row["posterior"]) for row in rows}
    if len(priors) <= 1:
        return {
            "probe_id": "",
            "action": "",
            "target_category": "",
            "expected_information_gain": 0.0,
            "p_confirm": 0.0,
            "discriminates": [],
            "why": "只有一个假设，探针无法带来区分增益",
        }

    hypotheses = {node.node_id: node for node in graph.hypotheses()}
    prior_entropy = entropy(list(priors.values()))
    probes = [item for item in (graph.meta.get("probes") or []) if isinstance(item, dict)]
    if not probes:
        return {
            "probe_id": "",
            "action": "",
            "target_category": "",
            "expected_information_gain": 0.0,
            "p_confirm": 0.0,
            "discriminates": [],
            "why": "图中没有登记候选探针（graph.meta['probes'] 为空）",
        }

    best: dict[str, Any] | None = None
    best_gain = -1.0
    ordered_probes = sorted(
        (item for item in probes if isinstance(item, dict)),
        key=lambda item: str(item.get("probe_id") or ""),
    )
    for probe in ordered_probes:
        probe_id = str(probe.get("probe_id") or "")
        action = str(probe.get("action") or "")
        target = str(probe.get("category") or "")
        if not action or not probe_id:
            continue
        likelihoods = {
            hyp_id: (_CONFIRM_LIKELIHOOD if node.category == target else _OTHER_LIKELIHOOD)
            for hyp_id, node in hypotheses.items()
            if hyp_id in priors
        }
        if not likelihoods:
            continue
        confirm_weights = [priors[hyp_id] * likelihoods[hyp_id] for hyp_id in likelihoods]
        refute_weights = [priors[hyp_id] * (1.0 - likelihoods[hyp_id]) for hyp_id in likelihoods]
        p_confirm = sum(confirm_weights)
        p_refute = max(0.0, 1.0 - p_confirm)
        posterior_confirm = _normalize(confirm_weights)
        posterior_refute = _normalize(refute_weights)
        expected_entropy = p_confirm * entropy(posterior_confirm) + p_refute * entropy(posterior_refute)
        gain = max(0.0, prior_entropy - expected_entropy)
        entry = {
            "probe_id": probe_id,
            "action": action,
            "target_category": target,
            "expected_information_gain": round(gain, 6),
            "p_confirm": round(p_confirm, 6),
            "discriminates": sorted(
                [hyp_id for hyp_id, node in hypotheses.items() if node.category == target],
                key=_hyp_sort_key,
            ),
            "cost": float(probe.get("cost") or 1.0),
            "why": (
                f"验证「{target or '未知类别'}」可把先验熵 {prior_entropy:.3f} 降到 "
                f"{expected_entropy:.3f}（EIG={gain:.3f}）"
            ),
        }
        if best is None or gain > best_gain + 1e-12:
            best = entry
            best_gain = gain

    if best is None or best_gain <= 0.0:
        return {
            "probe_id": "",
            "action": "",
            "target_category": "",
            "expected_information_gain": 0.0,
            "p_confirm": 0.0,
            "discriminates": [],
            "why": "候选探针都无法带来正的信息增益（假设分布已无区分空间）",
        }
    return best


def _hyp_sort_key(hypothesis_id: str) -> tuple[int, str]:
    text = str(hypothesis_id)
    if text.startswith("h") and text[1:].isdigit():
        return (int(text[1:]), text)
    return (10**9, text)
