"""溯因推理：证据 log-odds 合成 + softmax 后验 + 最小诊断集枚举。

OWNED BY teammate: knowledge（reason 包）。

模型（显式、可审计）：
- 每个假设的先验是 log-odds（`Node.prior`，0 = 不偏不倚）；
- 每条 `supports` 边贡献 `+edge.weight`（支持），每条 `contradicts` 边贡献
  `-contradict_factor * edge.weight`（反驳按 2.5 倍惩罚，矛盾证据必须显著降权）；
- `log_odds = prior + Σsupport - 2.5·Σcontradict`；
- 后验 = softmax(log_odds)，保证所有假设后验和为 1，且可把被矛盾证据击穿的假设
  压到 <0.2。

最小诊断集（minimal diagnosis）：
- 正向观测 = `observation=True` 的证据节点；
- 假设「解释」观测靠 `explains` 边（h → ev）；
- 枚举覆盖**所有正向观测**的最小基数假设集合（组合数上限 4096、候选假设上限 12）；
- 同一基数的所有解都返回（按 id 字典序排序），无法覆盖全部观测时返回空列表，
  并由 `cover_details` 给出无法解释的观测。
"""

from __future__ import annotations

import itertools
import math
from typing import Any

from .evidence import EvidenceGraph

__all__ = [
    "SUPPORT_WEIGHT",
    "CONTRADICT_FACTOR",
    "rank_hypotheses",
    "minimal_diagnoses",
    "cover_details",
]


#: 单条支持边的默认权重（调用方通常已把规则权重写进边权重，这里只做整体缩放）。
SUPPORT_WEIGHT = 1.0
#: 矛盾证据的惩罚倍数：一条矛盾边等价于 2.5 条支持边的反向效果。
CONTRADICT_FACTOR = 2.5


def _softmax(values: list[float]) -> list[float]:
    if not values:
        return []
    largest = max(values)
    exps = [math.exp(value - largest) for value in values]
    total = sum(exps)
    if total <= 0:  # pragma: no cover - 理论不可达，防御浮点下溢
        return [1.0 / len(values) for _ in values]
    return [value / total for value in exps]


def rank_hypotheses(
    graph: EvidenceGraph,
    *,
    support_weight: float = SUPPORT_WEIGHT,
    contradict_factor: float = CONTRADICT_FACTOR,
) -> list[dict[str, Any]]:
    """对图中所有假设做证据合成与排序，返回按后验降序的假设列表。

    每项字段：hyp_id / text / category / prior_log_odds / log_odds / posterior /
    support / contradict / explained / rule_ids。排序键 `(-posterior, hyp_id)`，
    确定性。
    """

    hypotheses = graph.hypotheses()
    if not hypotheses:
        return []

    rows: list[dict[str, Any]] = []
    for node in hypotheses:
        log_odds = float(node.prior or 0.0)
        support_ids: list[str] = []
        contradict_ids: list[str] = []
        rule_ids: list[str] = []
        for edge in graph.edges(dst=node.node_id, relation="supports"):
            source = graph.get(edge.src)
            source_weight = float(source.weight) if source is not None else 1.0
            log_odds += support_weight * float(edge.weight) * source_weight
            if edge.src not in support_ids:
                support_ids.append(edge.src)
            if edge.rule and edge.rule not in rule_ids:
                rule_ids.append(edge.rule)
        for edge in graph.edges(dst=node.node_id, relation="contradicts"):
            source = graph.get(edge.src)
            source_weight = float(source.weight) if source is not None else 1.0
            log_odds -= contradict_factor * float(edge.weight) * source_weight
            if edge.src not in contradict_ids:
                contradict_ids.append(edge.src)
            if edge.rule and edge.rule not in rule_ids:
                rule_ids.append(edge.rule)
        explained = [edge.dst for edge in graph.edges(src=node.node_id, relation="explains")]
        for rule_id in node.meta.get("rule_ids") or []:
            if str(rule_id) and str(rule_id) not in rule_ids:
                rule_ids.append(str(rule_id))
        rows.append(
            {
                "hyp_id": node.node_id,
                "text": node.text,
                "category": node.category,
                "prior_log_odds": round(float(node.prior or 0.0), 6),
                "log_odds": round(log_odds, 6),
                "posterior": 0.0,
                "support": support_ids,
                "contradict": contradict_ids,
                "explained": explained,
                "rule_ids": rule_ids,
            }
        )

    posteriors = _softmax([float(row["log_odds"]) for row in rows])
    for row, posterior in zip(rows, posteriors):
        row["posterior"] = round(posterior, 6)
    rows.sort(key=lambda row: (-float(row["posterior"]), str(row["hyp_id"])))
    return rows


def cover_details(
    graph: EvidenceGraph,
    *,
    max_candidates: int = 12,
    max_combinations: int = 4096,
) -> dict[str, Any]:
    """计算最小诊断集的中间信息（含未解释观测与截断标记），供审计使用。"""

    observations = graph.observations()
    candidates = [
        node.node_id
        for node in graph.hypotheses()
        if graph.edges(src=node.node_id, relation="explains")
    ][: max(1, int(max_candidates))]
    explainers: dict[str, list[str]] = {}
    uncovered: list[str] = []
    for observation in observations:
        sources = [
            edge.src
            for edge in graph.edges(dst=observation, relation="explains")
            if edge.src in candidates
        ]
        explainers[observation] = sorted(sources, key=_hyp_sort_key)
        if not sources:
            uncovered.append(observation)

    if not observations:
        return {
            "minimal": [],
            "observations": [],
            "candidates": candidates,
            "uncovered_observations": [],
            "combinations_examined": 0,
            "truncated": False,
            "reason": "没有需要解释的正向观测",
        }
    if uncovered:
        return {
            "minimal": [],
            "observations": observations,
            "candidates": candidates,
            "uncovered_observations": uncovered,
            "combinations_examined": 0,
            "truncated": False,
            "reason": "存在无法被候选假设解释的观测：无法形成完整诊断",
        }
    if not candidates:
        return {
            "minimal": [],
            "observations": observations,
            "candidates": [],
            "uncovered_observations": observations,
            "combinations_examined": 0,
            "truncated": False,
            "reason": "没有能解释观测的候选假设",
        }

    solutions: list[list[str]] = []
    examined = 0
    truncated = False
    for size in range(1, len(candidates) + 1):
        for combo in itertools.combinations(candidates, size):
            examined += 1
            if examined > max(1, int(max_combinations)):
                truncated = True
                break
            combo_set = set(combo)
            if all(any(source in combo_set for source in explainers[observation]) for observation in observations):
                solutions.append(list(combo))
        if truncated or solutions:
            break
    solutions.sort()
    return {
        "minimal": solutions,
        "observations": observations,
        "candidates": candidates,
        "uncovered_observations": [],
        "combinations_examined": examined,
        "truncated": truncated,
        "reason": "" if solutions else "在组合上限内未找到覆盖全部观测的最小集",
    }


def minimal_diagnoses(
    graph: EvidenceGraph,
    *,
    max_candidates: int = 12,
    max_combinations: int = 4096,
) -> list[list[str]]:
    """返回覆盖全部正向观测的**最小基数**假设集合列表（按 id 字典序，确定性）。"""

    return cover_details(
        graph,
        max_candidates=max_candidates,
        max_combinations=max_combinations,
    )["minimal"]


def _hyp_sort_key(hypothesis_id: str) -> tuple[int, str]:
    text = str(hypothesis_id)
    if text.startswith("h") and text[1:].isdigit():
        return (int(text[1:]), text)
    return (10**9, text)
