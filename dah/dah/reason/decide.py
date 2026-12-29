"""多准则决策：加权和 + TOPSIS 接近度 + 支配检测 + 权重敏感度。

OWNED BY teammate: knowledge（reason 包）。显式模型（全部可审计、无随机）：

1. 每个准则有方向（`max` 越大越好 / `min` 越小越好）与权重；
   原始分先做 min-max 归一化到 [0,1]（常数列记为 0.5，不产生虚假区分）；
2. 加权和 = Σ 归一化权重 × 归一化分；
3. TOPSIS 接近度 = D⁻ / (D⁺ + D⁻)，其中正/负理想解取各准则归一化后的最大/最小值，
   距离按加权欧氏距离；
4. 综合分 = 0.5×加权和 + 0.5×TOPSIS（两者都在 [0,1]，等权折中，显式固定）；
5. 支配检测：若 B 在所有准则上都不差于 A 且至少一项更好，则 A 被 B 支配；
6. 敏感度：逐个准则改变其原始权重（其余不动，重新归一化），二分搜索最小翻盘
   Δ；`robust = 所有准则最小翻盘 Δ ≥ 0.2 且冠军未被支配`。

公开接口：
    rank_options(options, criteria=None, *, weights=None) -> DecisionResult
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..schemas import DecisionResult

__all__ = ["rank_options", "MAX_SENSITIVITY_DELTA", "ROBUST_FLIP_DELTA"]

#: 敏感度扫描的最大绝对权重变化（原始权重单位）。
MAX_SENSITIVITY_DELTA = 1.0
#: 最小翻盘 Δ 达到该值才认为「稳健」。
ROBUST_FLIP_DELTA = 0.2
#: 粗扫步长（之后二分细化到 0.01）。
_SCAN_STEPS = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0)
#: 二分细化精度。
_REFINE = 0.01
_EPS = 1e-9


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _option_name(item: Any, index: int) -> str:
    if isinstance(item, str):
        return item.strip() or f"option{index + 1}"
    if isinstance(item, Mapping):
        for key in ("name", "option", "id"):
            if item.get(key):
                return str(item[key])
    return f"option{index + 1}"


def _option_scores(item: Any) -> dict[str, float]:
    if isinstance(item, str):
        return {}
    if not isinstance(item, Mapping):
        return {}
    nested = item.get("scores")
    if isinstance(nested, Mapping):
        return {str(key): _as_float(value) for key, value in nested.items()}
    ignored = {"name", "option", "id", "meta", "note", "desc", "description"}
    scores: dict[str, float] = {}
    for key, value in item.items():
        if key in ignored:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            scores[str(key)] = float(value)
    return scores


def _prepare_criteria(
    criteria: Sequence[Any] | None,
    options: list[dict[str, Any]],
    weights: Mapping[str, float] | None,
) -> list[dict[str, Any]]:
    raw: list[dict[str, Any]] = []
    if criteria:
        for index, item in enumerate(criteria):
            if isinstance(item, str):
                name, direction, weight = item.strip(), "max", 1.0
            elif isinstance(item, Mapping):
                name = str(item.get("name") or item.get("id") or item.get("criterion") or f"criterion{index + 1}")
                direction = str(item.get("direction") or "max").lower()
                weight = _as_float(item.get("weight"), 1.0)
            else:
                continue
            if direction not in ("max", "min"):
                direction = "max"
            raw.append({"name": name, "direction": direction, "weight": max(0.0, weight)})
    else:
        keys: list[str] = []
        for option in options:
            for key in option["scores"]:
                if key not in keys:
                    keys.append(key)
        for index, key in enumerate(sorted(keys)):
            raw.append({"name": key, "direction": "max", "weight": 1.0})
    if weights:
        for item in raw:
            if item["name"] in weights:
                item["weight"] = max(0.0, _as_float(weights[item["name"]], item["weight"]))
    total = sum(item["weight"] for item in raw)
    if total <= 0 and raw:
        for item in raw:
            item["weight"] = 1.0
        total = float(len(raw))
    for item in raw:
        item["normalized_weight"] = round(item["weight"] / total, 6) if total > 0 else 0.0
    return raw


def _normalize_matrix(
    options: list[dict[str, Any]], criteria: list[dict[str, Any]]
) -> list[dict[str, float]]:
    """返回每个选项在各准则上的归一化分（0..1，越大越好）。"""

    matrix: list[dict[str, float]] = [{item["name"]: 0.0 for item in criteria} for _ in options]
    for criterion in criteria:
        name = criterion["name"]
        values = [option["scores"].get(name) for option in options]
        present = [value for value in values if value is not None]
        if not present:
            for row in matrix:
                row[name] = 0.0
            continue
        low, high = min(present), max(present)
        for index, value in enumerate(values):
            if value is None:  # 缺失视为该准则最差
                matrix[index][name] = 0.0
                continue
            if high - low <= _EPS:
                matrix[index][name] = 0.5
            elif criterion["direction"] == "min":
                matrix[index][name] = (high - value) / (high - low)
            else:
                matrix[index][name] = (value - low) / (high - low)
    return matrix


def _metrics(
    matrix: list[dict[str, float]],
    criteria: list[dict[str, Any]],
    weights: list[float],
) -> tuple[list[float], list[float], list[float]]:
    """返回 (加权和, TOPSIS 接近度, 综合分) 三组指标。"""

    total = sum(weights)
    if total <= 0:
        normalized_weights = [1.0 / len(weights) for _ in weights] if weights else []
    else:
        normalized_weights = [value / total for value in weights]
    count = len(matrix)
    if count == 0 or not criteria:
        return [0.0] * count, [0.0] * count, [0.0] * count

    weighted_sum = [0.0] * count
    for index, row in enumerate(matrix):
        for position, criterion in enumerate(criteria):
            weighted_sum[index] += normalized_weights[position] * row[criterion["name"]]

    ideal: dict[str, float] = {}
    anti: dict[str, float] = {}
    for criterion in criteria:
        name = criterion["name"]
        column = [row[name] for row in matrix]
        ideal[name] = max(column)
        anti[name] = min(column)

    closeness = [0.0] * count
    for index, row in enumerate(matrix):
        d_plus = 0.0
        d_minus = 0.0
        for position, criterion in enumerate(criteria):
            name = criterion["name"]
            d_plus += (normalized_weights[position] * (row[name] - ideal[name])) ** 2
            d_minus += (normalized_weights[position] * (row[name] - anti[name])) ** 2
        d_plus = d_plus ** 0.5
        d_minus = d_minus ** 0.5
        denominator = d_plus + d_minus
        closeness[index] = 0.5 if denominator <= _EPS else d_minus / denominator

    combined = [
        round(0.5 * weighted_sum[index] + 0.5 * closeness[index], 6) for index in range(count)
    ]
    return (
        [round(value, 6) for value in weighted_sum],
        [round(value, 6) for value in closeness],
        combined,
    )


def _score_with_weights(
    matrix: list[dict[str, float]],
    criteria: list[dict[str, Any]],
    weights: list[float],
) -> list[float]:
    """用给定原始权重计算综合分（加权和与 TOPSIS 各占 50%）。"""

    return _metrics(matrix, criteria, weights)[2]


def _winner_for(
    matrix: list[dict[str, float]],
    criteria: list[dict[str, Any]],
    weights: list[float],
    names: list[str],
) -> tuple[str, list[float]]:
    scores = _score_with_weights(matrix, criteria, weights)
    best_index = 0
    for index in range(1, len(scores)):
        if scores[index] > scores[best_index] + _EPS or (
            abs(scores[index] - scores[best_index]) <= _EPS and names[index] < names[best_index]
        ):
            best_index = index
    return names[best_index], scores


def _find_flip(
    matrix: list[dict[str, float]],
    criteria: list[dict[str, Any]],
    weights: list[float],
    names: list[str],
    base_winner: str,
    criterion_index: int,
    sign: int,
) -> tuple[float | None, str]:
    """在给定准则权重上增加/减少，二分寻找最小翻盘 Δ（原始权重单位）。"""

    current = weights[criterion_index]
    max_delta = MAX_SENSITIVITY_DELTA

    def probe(delta: float) -> tuple[bool, str]:
        candidate = list(weights)
        if sign > 0:
            candidate[criterion_index] = current + delta
        else:
            candidate[criterion_index] = max(0.0, current - delta)
        winner, _scores = _winner_for(matrix, criteria, candidate, names)
        return winner != base_winner, winner

    low = 0.0
    high: float | None = None
    for step in _SCAN_STEPS:
        if step > max_delta + _EPS:
            break
        flipped, _winner = probe(step)
        if flipped:
            high = step
            break
        low = step
    if high is None and sign < 0:
        # 权重可以一路减到 0：显式测试「归零」这个端点
        flipped, winner = probe(current)
        if flipped:
            high = current
            low = 0.0
    if high is None:
        return None, ""
    winner = probe(high)[1]
    while high - low > _REFINE:
        middle = (low + high) / 2.0
        if probe(middle)[0]:
            high = middle
            winner = probe(middle)[1]
        else:
            low = middle
    return round(high, 2), winner


def _dominance(
    matrix: list[dict[str, float]], criteria: list[dict[str, Any]], names: list[str]
) -> dict[str, list[str]]:
    dominated: dict[str, list[str]] = {name: [] for name in names}
    for target in range(len(names)):
        for challenger in range(len(names)):
            if target == challenger:
                continue
            better_or_equal = True
            strictly_better = False
            for criterion in criteria:
                value_target = matrix[target][criterion["name"]]
                value_challenger = matrix[challenger][criterion["name"]]
                if value_challenger < value_target - _EPS:
                    better_or_equal = False
                    break
                if value_challenger > value_target + _EPS:
                    strictly_better = True
            if better_or_equal and strictly_better:
                dominated[names[target]].append(names[challenger])
    for name in dominated:
        dominated[name].sort()
    return dominated


def rank_options(
    options: Sequence[Any],
    criteria: Sequence[Any] | None = None,
    *,
    weights: Mapping[str, float] | None = None,
) -> DecisionResult:
    """多准则排序：返回 DecisionResult（winner/robust/sensitivity/rationale）。

    `options` 支持 `["A", "B"]` 或 `[{"name": "A", "scores": {"cost": 8, "speed": 6}}, ...]`
    （也可把分数平铺在 dict 里）；`criteria` 支持字符串或
    `{"name": "cost", "direction": "min", "weight": 0.5}`；`weights` 可覆盖准则权重。
    """

    prepared_options = [
        {"name": _option_name(item, index), "scores": _option_scores(item)}
        for index, item in enumerate(options or [])
    ]
    if not prepared_options:
        return DecisionResult(
            decision="没有可比选项（options 为空）",
            rationale=["缺少选项：至少需要两个可比较选项才能做多准则决策。"],
        )
    prepared_criteria = _prepare_criteria(criteria, prepared_options, weights)
    names = [item["name"] for item in prepared_options]
    if not prepared_criteria:
        return DecisionResult(
            decision="缺少评价准则，无法排序",
            options=[
                {"option": item["name"], "rank": index + 1, "combined": 0.0}
                for index, item in enumerate(prepared_options)
            ],
            winner="",
            robust=False,
            rationale=["没有提供准则，且选项中没有可识别的数值分。"],
        )

    matrix = _normalize_matrix(prepared_options, prepared_criteria)
    raw_weights = [float(item["weight"]) for item in prepared_criteria]
    weighted_sums, closeness, combined = _metrics(matrix, prepared_criteria, raw_weights)
    base_winner, _scores = _winner_for(matrix, prepared_criteria, raw_weights, names)
    dominated = _dominance(matrix, prepared_criteria, names)

    order = sorted(range(len(names)), key=lambda index: (-combined[index], names[index]))
    ranked_options: list[dict[str, Any]] = []
    for rank, index in enumerate(order):
        ranked_options.append(
            {
                "option": names[index],
                "rank": rank + 1,
                "weighted_sum": round(weighted_sums[index], 6),
                "topsis": round(closeness[index], 6),
                "combined": round(combined[index], 6),
                "dominated_by": dominated[names[index]],
                "raw_scores": dict(prepared_options[index]["scores"]),
                "normalized": {key: round(value, 6) for key, value in matrix[index].items()},
            }
        )

    sensitivity: list[dict[str, Any]] = []
    for index, criterion in enumerate(prepared_criteria):
        best_delta: float | None = None
        best_direction = ""
        best_winner = ""
        for sign, direction in ((1, "增加"), (-1, "减少")):
            delta, winner = _find_flip(
                matrix,
                prepared_criteria,
                raw_weights,
                names,
                base_winner,
                index,
                sign,
            )
            if delta is not None and (best_delta is None or delta < best_delta):
                best_delta, best_direction, best_winner = delta, direction, winner
        sensitivity.append(
            {
                "criterion": criterion["name"],
                "current_weight": round(float(criterion["weight"]), 6),
                "direction": best_direction,
                "flip_delta": best_delta,
                "new_winner": best_winner,
            }
        )

    robust = (
        base_winner not in set(dominated.get(base_winner, []))
        and all(
            item["flip_delta"] is None or float(item["flip_delta"]) >= ROBUST_FLIP_DELTA
            for item in sensitivity
        )
        and len(names) > 1
    )

    winner_score = round(combined[names.index(base_winner)], 6)
    runner_up = ""
    gap = 0.0
    if len(order) > 1:
        runner_up = names[order[1]]
        gap = round(combined[order[0]] - combined[order[1]], 6)
    weight_text = "、".join(
        f"{criterion['name']}={criterion['normalized_weight']:.2f}" for criterion in prepared_criteria
    )
    rationale: list[str] = [
        f"综合分 = 0.5×加权和 + 0.5×TOPSIS；冠军 {base_winner}（{winner_score:.3f}）"
        + (f"，第二名 {runner_up}（{gap:.3f} 差距）" if runner_up else "（唯一选项）"),
        f"归一化权重：{weight_text}。",
        "支配检测：冠军未被任何选项支配。"
        if base_winner not in set(dominated.get(base_winner, []))
        else "支配检测：存在支配冠军的选项（结论不可靠）。",
    ]
    flip_items = [item for item in sensitivity if item["flip_delta"] is not None]
    if flip_items:
        first = min(flip_items, key=lambda item: float(item["flip_delta"]))
        rationale.append(
            f"敏感度：{first['criterion']} 权重{first['direction']} "
            f"{first['flip_delta']:.2f} 会让冠军翻盘为 {first['new_winner']}。"
        )
    else:
        rationale.append(
            f"敏感度：所有准则权重在 {MAX_SENSITIVITY_DELTA:.1f} 以内变化都不翻盘（稳健）。"
        )
    decision = (
        f"选择 {base_winner}（综合分 {winner_score:.3f}；"
        f"稳健={'是' if robust else '否'}）。"
    )
    return DecisionResult(
        decision=decision,
        criteria=[
            {
                "criterion": criterion["name"],
                "direction": criterion["direction"],
                "weight": round(float(criterion["weight"]), 6),
                "normalized_weight": round(float(criterion["normalized_weight"]), 6),
            }
            for criterion in prepared_criteria
        ],
        options=ranked_options,
        winner=base_winner,
        robust=bool(robust),
        sensitivity=sensitivity,
        rationale=rationale,
    )
