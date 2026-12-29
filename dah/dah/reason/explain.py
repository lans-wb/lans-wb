"""推理结果渲染（中文 markdown）：只引用 ReasoningResult 里已有的事实，不新增图外信息。

OWNED BY teammate: knowledge（reason 包）。

硬约定：
- 只读取 `ReasoningResult` 的字段（hypotheses / conclusions / evidence_chain /
  contradictions / minimal_diagnoses / pending_checks / next_probe / confidence /
  rules_fired），不访问证据图、不引入任何输入之外的文本；
- 引用格式统一 `[evN]` / `[hN]` / `[fN]` / `[规则 id]`，都能在 result 里回查；
- 输出稳定：同一 result 永远生成同一文本（无时间戳、无集合迭代）。
"""

from __future__ import annotations

import re
from typing import Any

from ..diagnose import CATEGORY_CN
from ..schemas import ReasoningResult

__all__ = ["render_reasoning", "reasoning_thoughts", "decision_thoughts"]

_MAX_ITEMS = 6


def _category_label(category: str) -> str:
    text = str(category or "unknown")
    return CATEGORY_CN.get(text, text)


def _cite(ids: list[Any], *, limit: int = _MAX_ITEMS) -> str:
    items = [str(item) for item in (ids or []) if str(item)]
    if not items:
        return ""
    shown = items[:limit]
    suffix = "…" if len(items) > limit else ""
    return "".join(f"[{item}]" for item in shown) + suffix


def render_reasoning(result: ReasoningResult) -> str:
    """把推理结果组装成可审阅的中文 markdown（只组装，不推理）。"""

    if not isinstance(result, ReasoningResult):
        result = ReasoningResult.from_dict(result if isinstance(result, dict) else {})

    mode = str(result.mode or "auto")
    lines: list[str] = [
        f"# 推理报告（模式：{mode}；结论类别：{_category_label(result.category)}）",
    ]
    if result.question:
        lines.append(f"问题：{result.question}")
    lines.append(f"置信度：{float(result.confidence or 0.0):.3f}")

    # ---------------------------------------------------------------- 结论
    hypotheses = [item for item in (result.hypotheses or []) if isinstance(item, dict)]
    lines.append("\n## 结论（按后验降序）")
    if hypotheses:
        for rank, hypothesis in enumerate(hypotheses[:5], start=1):
            hyp_id = str(hypothesis.get("hyp_id") or "")
            text = str(hypothesis.get("text") or "（未命名假设）")
            posterior = float(hypothesis.get("posterior") or 0.0)
            cites = _cite(hypothesis.get("support") or [])
            rules = "、".join(str(item) for item in (hypothesis.get("rule_ids") or [])[:_MAX_ITEMS])
            line = f"{rank}. [{hyp_id}] {text}（后验 {posterior:.3f}）"
            if cites:
                line += f" 支持：{cites}"
            if rules:
                line += f"；规则：{rules}"
            lines.append(line)
            contradict = [str(item) for item in (hypothesis.get("contradict") or []) if str(item)]
            if contradict:
                lines.append(f"   - 反驳证据（已降权）：{_cite(contradict)}")
    else:
        lines.append("（没有可排序的假设：证据不足、输入为空或未命中规则）")

    # ---------------------------------------------------------------- 其他结论
    for conclusion in [item for item in (result.conclusions or []) if isinstance(item, dict)]:
        kind = str(conclusion.get("kind") or "")
        if kind == "decision":
            lines.append("\n## 决策结论")
            lines.append(f"{conclusion.get('decision') or '（无结论）'}")
            for option in [item for item in (conclusion.get("ranking") or []) if isinstance(item, dict)]:
                dominated = "、".join(str(item) for item in (option.get("dominated_by") or []))
                suffix = f"；被 {dominated} 支配" if dominated else ""
                lines.append(
                    f"- 第{option.get('rank')}名 {option.get('option')}"
                    f"（综合 {float(option.get('combined') or 0.0):.3f}{suffix}）"
                )
            for rationale in [str(item) for item in (conclusion.get("rationale") or []) if str(item)]:
                lines.append(f"- {rationale}")
        elif kind == "decision_error":
            lines.append("\n## 决策结论")
            lines.append(f"未生成决策：{conclusion.get('text') or '解析失败'}")
        elif kind == "spec_finding":
            severity = str(conclusion.get("severity") or "")
            rule_id = str(conclusion.get("rule_id") or "")
            dimension = str(conclusion.get("dimension") or "")
            quote = str(conclusion.get("quote") or "")
            suggestion = str(conclusion.get("suggestion") or "")
            line = f"- [{severity}] {dimension}（[{rule_id}]）"
            if quote:
                line += f"：{quote}"
            if suggestion:
                line += f" → {suggestion}"
            lines.append(line)
        elif kind == "spec_summary":
            lines.append("\n## 规约体检")
            lines.append(str(conclusion.get("summary") or ""))
        elif kind == "impact_hint":
            lines.append("\n## 影响提示")
            changed = "、".join(str(item) for item in (conclusion.get("changed_files") or []))
            lines.append(f"改动文件：{changed or '（未解析到路径）'}")
            lines.append(str(conclusion.get("note") or ""))

    # ---------------------------------------------------------------- 最小诊断集
    lines.append("\n## 最小诊断集")
    diagnoses = [list(item) for item in (result.minimal_diagnoses or []) if isinstance(item, (list, tuple))]
    if diagnoses:
        for index, diagnosis in enumerate(diagnoses[:5], start=1):
            lines.append(f"{index}. " + " + ".join(f"[{item}]" for item in diagnosis))
        if len(diagnoses) > 5:
            lines.append(f"（其余 {len(diagnoses) - 5} 个同基数解已省略）")
    else:
        lines.append("（无：不存在能覆盖全部观测的最小假设集合，或观测未被任何假设解释）")

    # ---------------------------------------------------------------- 证据链
    lines.append("\n## 证据链")
    chain = [str(item) for item in (result.evidence_chain or []) if str(item)]
    if chain:
        for item in chain[:20]:
            lines.append(f"- {item}")
        if len(chain) > 20:
            lines.append(f"（其余 {len(chain) - 20} 条已省略）")
    else:
        lines.append("（无证据链记录）")

    # ---------------------------------------------------------------- 矛盾
    contradictions = [str(item) for item in (result.contradictions or []) if str(item)]
    if contradictions:
        lines.append("\n## 矛盾与降权")
        for item in contradictions[:10]:
            lines.append(f"- {item}")

    # ---------------------------------------------------------------- 待验证
    pending = [str(item) for item in (result.pending_checks or []) if str(item)]
    lines.append("\n## 待验证")
    if pending:
        for item in pending[:10]:
            lines.append(f"- {item}")
    else:
        lines.append("（无需额外验证）")

    # ---------------------------------------------------------------- 下一步探针
    lines.append("\n## 下一步探针")
    probe = result.next_probe if isinstance(result.next_probe, dict) else {}
    if probe.get("action"):
        lines.append(
            f"- 动作：{probe.get('action')}"
            f"（目标类别：{_category_label(str(probe.get('target_category') or 'unknown'))}；"
            f"期望信息增益：{float(probe.get('expected_information_gain') or 0.0):.3f}）"
        )
        discriminates = _cite(list(probe.get("discriminates") or []))
        if discriminates:
            lines.append(f"- 可区分假设：{discriminates}")
        if probe.get("why"):
            lines.append(f"- 理由：{probe.get('why')}")
    else:
        lines.append(f"- 无建议探针：{probe.get('why') or '证据已足以判断，无需额外验证'}")
        if not probe:
            lines[-1] = "- 无建议探针：当前结论不依赖额外验证"

    # ---------------------------------------------------------------- 规则触发
    rules_fired = [str(item) for item in (result.rules_fired or []) if str(item)]
    if rules_fired:
        lines.append("\n## 命中规则")
        lines.append("、".join(rules_fired[:_MAX_ITEMS * 3]) + ("…" if len(rules_fired) > _MAX_ITEMS * 3 else ""))

    return "\n".join(lines)


# ===========================================================================
# 思考转写（供 dah/think.py 的 ThoughtTrace 直接 step(**item) 消费）
# ===========================================================================
#: 思考项固定键（Lead 接线契约）：{kind, title, detail, evidence, decision, confidence}
_THOUGHT_KEYS = ("kind", "title", "detail", "evidence", "decision", "confidence")
_MAX_TEXT = 160


def _as_payload(result: Any) -> dict[str, Any]:
    """把 ReasoningResult / dict-like 统一转成 dict（非法输入返回空 dict）。"""

    if isinstance(result, dict):
        return dict(result)
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        try:
            payload = to_dict()
        except Exception:  # noqa: BLE001 - 思考转写不能因坏对象崩溃
            payload = None
        if isinstance(payload, dict):
            return payload
    return {}


def _thought(
    kind: str,
    title: str,
    detail: str = "",
    *,
    evidence: list[str] | None = None,
    decision: str = "",
    confidence: float | None = None,
) -> dict[str, Any]:
    """构造固定键的思考项（只搬运传入值，不补写事实）。"""

    return {
        "kind": str(kind),
        "title": str(title),
        "detail": str(detail),
        "evidence": [str(item) for item in (evidence or []) if str(item)],
        "decision": str(decision),
        "confidence": None if confidence is None else round(float(confidence), 6),
    }


def _fmt(value: Any, digits: int = 3, default: str = "未提供") -> str:
    if value is None or isinstance(value, bool):
        return default
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return default


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _evidence_ids(texts: list[str]) -> list[str]:
    """从证据链/矛盾文本中提取 `[ev1]`/`[h2]` 形式的引用 id（保序去重）。"""

    found: list[str] = []
    for text in texts:
        for token in re.findall(r"\[([^\[\]\s]{1,80})\]", str(text)):
            if token not in found:
                found.append(token)
    return found


def _unique(items: list[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _ev_only(items: list[str]) -> list[str]:
    """只保留证据节点 id（ev*），用于「观测」步骤的证据字段。"""

    return [item for item in items if str(item).startswith("ev")]


def _clip_text(text: str, limit: int = _MAX_TEXT) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _spec_thoughts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """spec 模式的思考项：只复述 findings/summary 字段。"""

    thoughts: list[dict[str, Any]] = []
    for conclusion in [item for item in (payload.get("conclusions") or []) if isinstance(item, dict)]:
        kind = str(conclusion.get("kind") or "")
        if kind == "spec_summary":
            thoughts.append(
                _thought(
                    "spec_summary",
                    "规约体检评分",
                    f"{conclusion.get('summary') or ''}（conclusions[].score={_fmt(conclusion.get('score'), 0)}）",
                )
            )
        elif kind == "spec_finding":
            thoughts.append(
                _thought(
                    "spec_finding",
                    f"规约发现 [{conclusion.get('rule_id')}] {conclusion.get('dimension')}",
                    f"严重度 {conclusion.get('severity')}；引文：{conclusion.get('quote') or '（无）'}；"
                    f"建议：{conclusion.get('suggestion') or '（无）'}（conclusions[].rule_id/quote/suggestion）",
                )
            )
    return thoughts


def _impact_thoughts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """impact 模式的思考项：只复述 changed_files/note 字段。"""

    thoughts: list[dict[str, Any]] = []
    for conclusion in [item for item in (payload.get("conclusions") or []) if isinstance(item, dict)]:
        if str(conclusion.get("kind") or "") != "impact_hint":
            continue
        changed = "、".join(str(item) for item in (conclusion.get("changed_files") or []))
        thoughts.append(
            _thought(
                "impact",
                "影响提示",
                f"改动文件：{changed or '（未解析到路径）'}（conclusions[].changed_files）；"
                f"{conclusion.get('note') or ''}",
            )
        )
    return thoughts


def _critique_payload_thoughts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """原始 critique_spec 输出（{score, ok, findings[], summary}）→ 思考步骤。"""

    findings = [item for item in (payload.get("findings") or []) if isinstance(item, dict)]
    if not findings and "score" not in payload:
        return []
    thoughts: list[dict[str, Any]] = []
    score = payload.get("score")
    ok = bool(payload.get("ok"))
    thoughts.append(
        _thought(
            "spec_summary",
            f"规约体检：{'通过' if ok else '发现高风险问题'}",
            f"{payload.get('summary') or ''}（score={_fmt(score, 0)}、ok={ok}；critique_spec 字段）",
        )
    )
    for finding in findings[:12]:
        thoughts.append(
            _thought(
                "spec_finding",
                f"规约发现 [{finding.get('rule_id')}] {finding.get('dimension') or ''}",
                f"严重度 {finding.get('severity') or ''}；引文：{finding.get('quote') or '（无）'}；"
                f"建议：{finding.get('suggestion') or '（无）'}（findings[].rule_id/quote/suggestion）",
            )
        )
    thoughts.append(
        _thought(
            "conclusion",
            f"规约体检结论：score {_fmt(score, 0)}/100，{'无高风险问题' if ok else '存在高风险问题'}",
            f"共 {len(findings)} 条发现（findings）；"
            f"严重度统计 高={int((payload.get('stats') or {}).get('high') or 0)}、"
            f"中={int((payload.get('stats') or {}).get('medium') or 0)}、"
            f"低={int((payload.get('stats') or {}).get('low') or 0)}（stats）",
            confidence=(float(score) / 100.0) if isinstance(score, (int, float)) else None,
        )
    )
    return thoughts


def _risk_payload_thoughts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """原始 risk_register 输出（{risks[], count, max_rpn}）→ 思考步骤。"""

    risks = [item for item in (payload.get("risks") or []) if isinstance(item, dict)]
    if not risks:
        return []
    thoughts: list[dict[str, Any]] = []
    for risk in risks[:10]:
        severity = risk.get("severity")
        occurrence = risk.get("occurrence")
        detection = risk.get("detection")
        thoughts.append(
            _thought(
                "risk",
                f"风险 {risk.get('risk_id')}：RPN {risk.get('rpn')}"
                f"（{severity}×{occurrence}×{detection}）",
                f"{risk.get('kind') or ''}｜{risk.get('scope') or ''}：{risk.get('description') or ''}"
                f"（risks[].rpn/severity/occurrence/detection）；缓解：{risk.get('mitigation') or ''}",
                decision=str(risk.get("mitigation") or ""),
            )
        )
    top = risks[0]
    thoughts.append(
        _thought(
            "conclusion",
            f"风险登记：{int(payload.get('count') or len(risks))} 条，最高 RPN {payload.get('max_rpn') or top.get('rpn')}",
            f"最高风险 {top.get('risk_id')}：{top.get('description') or ''}"
            f"（risks[0]，RPN={top.get('rpn')}）；缓解：{top.get('mitigation') or ''}",
            decision=f"优先处理 {top.get('risk_id')}",
        )
    )
    return thoughts


def reasoning_thoughts(result: Any) -> list[dict[str, Any]]:
    """把 ReasoningResult（或 dict-like）转写成「大声思考」步骤列表。

    固定键：`kind/title/detail/evidence/decision/confidence`；所有数字都直接取自
    result 字段（detail 里标注来源字段名，便于审计），本函数不产生新事实。
    空证据时只输出「不编造」的说明与结论，不给出任何根因数值。
    """

    payload = _as_payload(result)
    if not payload:
        return [
            _thought(
                "note",
                "没有可转写的推理结果",
                "输入为空或不是 ReasoningResult：不生成任何思考步骤（不编造）。",
            )
        ]

    # 原始 critique_spec / risk_register 输出（CLI --spec / --plan 直接传的 dict）：
    # 没有 hypotheses 字段，按对应字段转写，不冒充失败归因。
    if not payload.get("hypotheses"):
        critique_thoughts = _critique_payload_thoughts(payload)
        if critique_thoughts:
            return critique_thoughts[:60]
        risk_thoughts = _risk_payload_thoughts(payload)
        if risk_thoughts:
            return risk_thoughts[:60]

    thoughts: list[dict[str, Any]] = []
    question = str(payload.get("question") or "")
    category = str(payload.get("category") or "unknown")
    hypotheses = [item for item in (payload.get("hypotheses") or []) if isinstance(item, dict)]
    evidence_chain = [str(item) for item in (payload.get("evidence_chain") or []) if str(item)]
    trace = [item for item in (payload.get("trace") or []) if isinstance(item, dict)]
    rules_fired = [str(item) for item in (payload.get("rules_fired") or []) if str(item)]
    contradictions = [str(item) for item in (payload.get("contradictions") or []) if str(item)]
    minimal = [item for item in (payload.get("minimal_diagnoses") or []) if isinstance(item, (list, tuple))]
    pending = [str(item) for item in (payload.get("pending_checks") or []) if str(item)]
    probe = payload.get("next_probe") if isinstance(payload.get("next_probe"), dict) else {}
    confidence = _as_float(payload.get("confidence"))

    # 1) 观测与证据抽取（计数来自 rules_fired/evidence_chain/trace）
    observation_evidence = _evidence_ids(evidence_chain)
    for item in trace:
        observation_evidence.extend(str(ev) for ev in (item.get("from_evidence") or []))
    thoughts.append(
        _thought(
            "observation",
            "抽取观测与证据",
            f"问题：{_clip_text(question) or '（未提供）'}；"
            f"命中规则 {len(rules_fired)} 条（rules_fired）、证据链 {len(evidence_chain)} 行（evidence_chain）、"
            f"推导轨迹 {len(trace)} 条（trace）",
            evidence=_ev_only(_unique(observation_evidence)),
        )
    )

    # 2) 规则命中与推导轨迹（数值/变量来自 trace[i]）
    for index, item in enumerate(trace[:8]):
        values = item.get("values") if isinstance(item.get("values"), dict) else {}
        thoughts.append(
            _thought(
                "rule",
                f"规则 {item.get('rule')} 命中（第 {item.get('round')} 轮）",
                f"产出事实 {item.get('fact')}（trace[{index}].fact）；变量 {values or '无'}（trace[{index}].values）；"
                f"来源证据 {item.get('from_evidence') or '无'}、依赖事实 {item.get('from_facts') or '无'}",
                evidence=[str(ev) for ev in (item.get("from_evidence") or []) if str(ev)],
            )
        )

    # 3) 假设后验（posterior/log_odds/prior 全部来自 hypotheses[i]）
    for index, hypothesis in enumerate(hypotheses[:5]):
        posterior = _as_float(hypothesis.get("posterior"))
        support = [str(item) for item in (hypothesis.get("support") or []) if str(item)]
        contradict = [str(item) for item in (hypothesis.get("contradict") or []) if str(item)]
        rule_ids = [str(item) for item in (hypothesis.get("rule_ids") or []) if str(item)]
        thoughts.append(
            _thought(
                "hypothesis",
                f"假设 [{hypothesis.get('hyp_id')}] {_clip_text(str(hypothesis.get('text') or ''))}",
                # 括号里给**完整路径**（hypotheses[i].xxx）：只写短名（log_odds）时，
                # 模型按字面去 reasoning.log_odds 找会找不到——虽然字段确实在同级对象里，
                # 但读者没有"基准对象"这个概念（第 56 轮实测：19 处标注里 10 处短名不可直接解析）。
                f"后验 {_fmt(hypothesis.get('posterior'))}（hypotheses[{index}].posterior）；"
                f"log-odds {_fmt(hypothesis.get('log_odds'))}（hypotheses[{index}].log_odds）、"
                f"先验 {_fmt(hypothesis.get('prior_log_odds'))}（hypotheses[{index}].prior_log_odds）；"
                f"支持 {len(support)} 条（hypotheses[{index}].support）、"
                f"反驳 {len(contradict)} 条（hypotheses[{index}].contradict）；"
                f"规则：{'、'.join(rule_ids) or '（无）'}（hypotheses[{index}].rule_ids）",
                evidence=_unique(support + contradict),
                confidence=posterior,
            )
        )

    # 4) 矛盾证据降权（contradictions）
    if contradictions:
        thoughts.append(
            _thought(
                "contradiction",
                "矛盾证据降权",
                "；".join(contradictions[:5]) + f"（contradictions，共 {len(contradictions)} 条）",
                evidence=_evidence_ids(contradictions),
            )
        )

    # 5) 最小诊断集（minimal_diagnoses）
    if minimal:
        solutions = [" + ".join(str(hyp_id) for hyp_id in solution) for solution in minimal[:5]]
        thoughts.append(
            _thought(
                "diagnosis",
                "最小诊断集",
                "；".join(solutions) + f"（minimal_diagnoses，共 {len(minimal)} 个同基数解）",
                evidence=_unique([str(hyp_id) for solution in minimal for hyp_id in solution]),
            )
        )

    # 6) 待验证（pending_checks）
    if pending:
        thoughts.append(
            _thought(
                "pending",
                "待验证",
                "；".join(pending[:6]) + f"（pending_checks，共 {len(pending)} 条）",
            )
        )

    # 7) 下一步探针（next_probe.*）
    if probe.get("action"):
        discriminates = [str(item) for item in (probe.get("discriminates") or []) if str(item)]
        thoughts.append(
            _thought(
                "probe",
                "下一步探针",
                f"{probe.get('action')}（next_probe.action）；"
                f"目标类别 {probe.get('target_category') or 'unknown'}（next_probe.target_category）；"
                f"期望信息增益 {_fmt(probe.get('expected_information_gain'))}（next_probe.expected_information_gain）；"
                f"可区分假设 {', '.join(discriminates) or '（无）'}（next_probe.discriminates）",
                evidence=discriminates,
                decision=str(probe.get("action") or ""),
            )
        )

    # 8) spec / impact 模式的结构化结论
    thoughts.extend(_spec_thoughts(payload))
    thoughts.extend(_impact_thoughts(payload))

    # 9) 决策结论（仅当 result 真的是决策结论时；避免 spec/risk 委托回环）
    if _decision_payload(payload) is not None:
        thoughts.extend(decision_thoughts(payload))

    # 10) 结论（hypotheses[0] / confidence / rules_fired）
    if hypotheses:
        top = hypotheses[0]
        support = [str(item) for item in (top.get("support") or []) if str(item)]
        thoughts.append(
            _thought(
                "conclusion",
                f"结论：{_category_label(category)}（{category}）；最高后验 [{top.get('hyp_id')}]",
                f"最高后验假设 [{top.get('hyp_id')}] {_clip_text(str(top.get('text') or ''))}；"
                f"置信度 {_fmt(payload.get('confidence'))}（confidence）；"
                f"命中规则：{'、'.join(rules_fired) or '（无）'}（rules_fired）",
                evidence=support,
                decision=f"采纳 [{top.get('hyp_id')}] {_clip_text(str(top.get('text') or ''))}",
                confidence=confidence,
            )
        )
    else:
        thoughts.append(
            _thought(
                "conclusion",
                f"结论：{_category_label(category)}（{category}）；无可用证据，不生成根因",
                f"hypotheses 为空（confidence={_fmt(payload.get('confidence'))}）：不编造原因；"
                "请补充错误输出、日志或复现命令后重试。",
                confidence=confidence,
            )
        )
    return thoughts[:60]


def _decision_payload(result: Any) -> dict[str, Any] | None:
    """从 ReasoningResult/DecisionResult/dict 中定位决策结论 dict。"""

    payload = _as_payload(result)
    if not payload:
        return None
    if payload.get("winner") is not None and isinstance(payload.get("options"), list):
        return payload
    for conclusion in [item for item in (payload.get("conclusions") or []) if isinstance(item, dict)]:
        if str(conclusion.get("kind") or "") == "decision":
            return conclusion
    return None


def decision_thoughts(result: Any) -> list[dict[str, Any]]:
    """把决策结果（DecisionResult / 含 decision 结论的 ReasoningResult）转写成思考步骤。

    固定键：`kind/title/detail/evidence/decision/confidence`；准则权重、加权和、
    TOPSIS、支配、敏感度、稳健性、赢家数值全部直接取自结果字段（detail 标注来源）。
    非决策结果返回空列表（不编造决策）；若输入是 `mode="spec"/"risk"` 的推理结果
    （CLI/MCP 会把这两个模式路由到本函数），自动委托 `reasoning_thoughts` 输出
    规约发现/风险假设步骤，而不是伪造决策数值。
    """

    decision = _decision_payload(result)
    if decision is None:
        payload = _as_payload(result)
        mode = str(payload.get("mode") or "")
        if mode in ("spec", "risk") and (payload.get("conclusions") or payload.get("hypotheses")):
            return reasoning_thoughts(payload)
        return []
    thoughts: list[dict[str, Any]] = []
    criteria = [item for item in (decision.get("criteria") or []) if isinstance(item, dict)]
    options = [item for item in (decision.get("options") or []) if isinstance(item, dict)]
    sensitivity = [item for item in (decision.get("sensitivity") or []) if isinstance(item, dict)]
    winner = str(decision.get("winner") or "")
    robust = bool(decision.get("robust"))

    # 1) 准则与权重（criteria[i].weight/normalized_weight）
    for index, criterion in enumerate(criteria):
        thoughts.append(
            _thought(
                "criteria",
                f"准则 {criterion.get('criterion')}（{criterion.get('direction')}）",
                f"原始权重 {_fmt(criterion.get('weight'))}（criteria[{index}].weight）→ "
                f"归一权重 {_fmt(criterion.get('normalized_weight'))}（normalized_weight）",
            )
        )

    # 2) 各选项评分（options[i].weighted_sum/topsis/combined/rank）
    ordered = sorted(
        options,
        key=lambda item: (int(item.get("rank") or 10**6), str(item.get("option") or "")),
    )
    for index, option in enumerate(ordered):
        dominated = [str(item) for item in (option.get("dominated_by") or []) if str(item)]
        thoughts.append(
            _thought(
                "option",
                f"选项 {option.get('option')}：综合分 {_fmt(option.get('combined'))}（排名 {option.get('rank')}）",
                f"加权和 {_fmt(option.get('weighted_sum'))}（options[{index}].weighted_sum）；"
                f"TOPSIS 接近度 {_fmt(option.get('topsis'))}（options[{index}].topsis）；"
                f"综合分 {_fmt(option.get('combined'))}（combined）"
                + (f"；被 {'、'.join(dominated)} 支配（dominated_by）" if dominated else ""),
                confidence=_as_float(option.get("combined")),
            )
        )

    # 3) 支配检测（options[].dominated_by）
    dominated_pairs = [
        f"{option.get('option')} 被 {'、'.join(str(item) for item in option.get('dominated_by') or [])} 支配"
        for option in ordered
        if option.get("dominated_by")
    ]
    thoughts.append(
        _thought(
            "dominance",
            "支配检测",
            ("；".join(dominated_pairs) if dominated_pairs else "没有选项被其它选项支配")
            + "（options[].dominated_by）",
        )
    )

    # 4) 敏感度（sensitivity[i].flip_delta/direction/new_winner）
    for index, item in enumerate(sensitivity):
        if item.get("flip_delta") is None:
            detail = (
                f"权重变化不会翻盘（sensitivity[{index}].flip_delta=null）："
                "在最大扫描范围内冠军不变"
            )
        else:
            detail = (
                f"{item.get('criterion')} 权重{item.get('direction') or '增加'} "
                f"{_fmt(item.get('flip_delta'), 2)} 会让冠军翻盘为 {item.get('new_winner')}"
                f"（sensitivity[{index}].flip_delta/direction/new_winner）"
            )
        thoughts.append(
            _thought(
                "sensitivity",
                f"敏感度：{item.get('criterion')}",
                detail,
                decision=str(item.get("direction") or ""),
            )
        )

    # 5) 稳健性（robust）
    thoughts.append(
        _thought(
            "robust",
            f"稳健性：{'稳健' if robust else '不稳健'}",
            f"robust={robust}（robust）；准则数 {len(criteria)}、选项数 {len(options)}；"
            f"翻盘阈值与扫描范围来自 decide.ROBUST_FLIP_DELTA/MAX_SENSITIVITY_DELTA",
            decision="稳健" if robust else "不稳健",
        )
    )

    # 6) 结论（winner/combined/decision 文本）
    winner_combined = None
    for option in options:
        if str(option.get("option")) == winner:
            winner_combined = _as_float(option.get("combined"))
            break
    thoughts.append(
        _thought(
            "conclusion",
            f"决策结论：选择 {winner or '（无）'}",
            f"{decision.get('decision') or ''}（decision）；"
            f"综合分 {_fmt(winner_combined)}（options[].combined）；"
            f"稳健={'是' if robust else '否'}（robust）",
            decision=f"选择 {winner}" if winner else "",
            confidence=winner_combined,
        )
    )
    return thoughts[:40]
