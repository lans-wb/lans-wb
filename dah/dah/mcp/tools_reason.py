"""`reason` 工具的适配层：把 dah.reason 真实推理引擎包成 MCP 工具用的确定性结果。

对外只暴露 `reason_bundle(...)` 一个函数（供 `dah.mcp_server.tool_reason` 调用）：

mode 语义（与 dah.reason 对齐）：
- ``failure`` / ``auto`` / ``impact``：`dah.reason.analyze_text`（规则引擎：证据→假设→后验排序）
- ``spec``：`dah.reason.critique_spec`（规格评审：findings / score）
- ``risk``：`dah.reason.risk_register`（计划风险登记：severity×occurrence×detection=RPN）
- ``decision``：`dah.reason.rank_options`（多准则：加权和 + TOPSIS + 支配检测 + 敏感度）

返回统一形状（引擎可用时 ``engine="dah.reason"``）：
    engine / mode / question / category / hypotheses(前 3，含 claim/posterior/support) /
    minimal_diagnoses / evidence_chain / contradictions / pending_checks / next_probe /
    confidence / risks(关键词补充扫描) / gaps / findings / decision / heuristic /
    rules_fired / conclusions / text / elapsed_ms / engine_error
- spec 额外：findings / score / stats / ok
- risk 额外：risks 为登记条目（按 RPN 降序 top 5 放 top_risks）
- decision 额外：decision 为 DecisionResult dict（winner/robust/options/sensitivity）

设计原则：
- **必须真走引擎**：DSH 里 `mcp__dah__reason` 的推理结论来自 dah.reason，不是本文件的启发式；
- **降级显式**：引擎 import/调用异常时保留确定性启发式兜底，但 ``engine="fallback"`` 且
  输出 ``engine_error``，绝不把启发式伪装成引擎结论；
- 结果确定性：无随机数、无时间戳（elapsed_ms 仅表示本次调用耗时），同输入可复现。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping, Sequence

from ..schemas import REASON_MODES

#: 输出的假设最多保留条数（DSH 上下文友好）
MAX_HYPOTHESES = 3
#: 单次返回文本上限（防止异常长报告撑爆上下文）
MAX_TEXT_CHARS = 16_000
#: 风险登记里额外保留的 top 条数
MAX_TOP_RISKS = 5

#: 启发式风险规则（仅在引擎降级/补充扫描时使用；不含语义理解，只做"提到过"提示）
_RISK_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("外部网络/API", ("联网", "网络", "http://", "https://", "爬虫", "下载", "api 调用")),
    ("LLM 依赖", ("llm", "大模型", "openai", "模型调用", "gpt", "推理服务")),
    ("第三方依赖", ("第三方", "pip install", "npm install", "依赖包", "外部库")),
    ("破坏性文件操作", ("删除", "清空", "覆盖", "格式化", "rm -rf")),
    ("权限/隐私", ("权限", "隐私", "密码", "密钥", "管理员", "敏感")),
    ("确定性风险", ("随机", "多线程", "并发", "异步", "时间戳")),
)
_TOKEN_SPLIT = re.compile(r"[，,。；;、\s:：/\\|（）()\[\]{}]+")


# ---------------------------------------------------------------------------
# 参数归一化
# ---------------------------------------------------------------------------
def _normalize_mode(mode: Any) -> str:
    resolved = str(mode or "auto").strip().lower()
    if resolved not in REASON_MODES:
        raise ValueError(f"mode 非法: {mode!r}（可选: {', '.join(REASON_MODES)}）")
    return resolved


def _json_payload(raw: str) -> Any:
    """把文本解析成 JSON（mode=risk/decision 的简写入口）；失败抛 ValueError。"""
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"需要 JSON 结构（对象/数组）：{exc}") from exc


def _normalize_options(options: Any) -> list[Any]:
    """选项统一成 list：支持数组 / JSON 字符串 / 单个对象或字符串。"""
    if options is None:
        return []
    if isinstance(options, str):
        text = options.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return [text]  # 单个字符串选项（引擎会给出"缺少评价准则"的判定）
        return _normalize_options(parsed)
    if isinstance(options, dict):
        nested = options.get("options")
        if isinstance(nested, (list, tuple)):
            return _normalize_options(nested)
        return [options]
    if isinstance(options, (list, tuple)):
        return [
            item
            for item in options
            if item is not None and not (isinstance(item, str) and not item.strip())
        ]
    return [options]


def _normalize_criteria(criteria: Any) -> list[str]:
    if criteria is None:
        return []
    if isinstance(criteria, str):
        return [criteria.strip()] if criteria.strip() else []
    if isinstance(criteria, (list, tuple)):
        return [str(item).strip() for item in criteria if str(item).strip()]
    return [str(criteria).strip()] if str(criteria).strip() else []


def _normalize_weights(weights: Any) -> dict[str, float] | None:
    if not isinstance(weights, dict) or not weights:
        return None
    normalized: dict[str, float] = {}
    for key, value in weights.items():
        try:
            normalized[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return normalized or None


def _option_label(option: Any) -> str:
    """把决策选项（字符串 / dict）归一成可读标签。"""
    if isinstance(option, dict):
        for key in ("name", "option", "title", "label"):
            value = option.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return json.dumps(option, ensure_ascii=False, default=str)[:120]
    return str(option).strip()


# ---------------------------------------------------------------------------
# 启发式补充（仅降级/补充，不冒充引擎结论）
# ---------------------------------------------------------------------------
def risk_findings(text: str) -> list[dict[str, Any]]:
    """关键词风险扫描（每条含规则名/关键词/上下文引用）。"""
    if not text:
        return []
    lowered = text.lower()
    findings: list[dict[str, Any]] = []
    for rule, words in _RISK_RULES:
        for word in words:
            index = lowered.find(word.lower())
            if index < 0:
                continue
            findings.append(
                {
                    "rule": rule,
                    "keyword": word,
                    "quote": text[max(0, index - 24): index + 48].replace("\n", " "),
                }
            )
            break
    return findings


def open_gaps(text: str) -> list[str]:
    """从文本里抽取未决项（优先复用 dah.context 的 open 事实，失败则关键词兜底）。"""
    if not text:
        return []
    try:
        from ..context import extract_facts

        gaps = [fact.text for fact in extract_facts(text) if fact.kind == "open"]
        if gaps:
            return gaps
    except Exception:  # noqa: BLE001 - 上下文抽取不可用不影响推理
        pass
    markers = ("待定", "待确认", "TODO", "未决", "待补充")
    return [text[i: i + 60] for marker in markers for i in [text.find(marker)] if i >= 0][:5]


def _score_options(
    options: Sequence[str], text: str, risks: Sequence[dict[str, Any]]
) -> dict[str, Any] | None:
    """选项启发式打分：与原文关键词重合加分、命中风险词扣分（仅作初判）。"""
    if not options:
        return None
    tokens = [token for token in _TOKEN_SPLIT.split(text or "") if len(token) >= 2][:20]
    scored: list[dict[str, Any]] = []
    for index, option in enumerate(options):
        overlap = [token for token in tokens if token in option]
        hits = [item["keyword"] for item in risks if item["keyword"].lower() in option.lower()]
        score = round(len(overlap) * 1.0 - len(hits) * 1.5 - len(option) * 0.01, 3)
        reasons: list[str] = []
        if overlap:
            reasons.append(f"与原文关键词重合 {len(overlap)} 处: {', '.join(overlap[:5])}")
        if hits:
            reasons.append(f"命中风险词: {', '.join(hits)}")
        if not reasons:
            reasons.append("与原文无明显关键词关联，也未见风险词")
        scored.append({"option": option, "score": score, "index": index, "reasons": reasons})
    scored.sort(key=lambda item: (-item["score"], item["index"]))
    return {
        "winner": scored[0]["option"],
        "options": scored,
        "basis": "关键词重合度 − 风险词惩罚（启发式初判，非语义结论）",
    }


# ---------------------------------------------------------------------------
# 引擎输出 → 统一 bundle
# ---------------------------------------------------------------------------
def _brief_hypothesis(hypothesis: Any) -> dict[str, Any]:
    if not isinstance(hypothesis, dict):
        return {"claim": str(hypothesis), "posterior": 0.0, "support": []}
    posterior = hypothesis.get("posterior")
    try:
        posterior_value = float(posterior)
    except (TypeError, ValueError):
        posterior_value = 0.0
    support = hypothesis.get("support")
    return {
        "hyp_id": str(hypothesis.get("hyp_id") or ""),
        "claim": str(hypothesis.get("claim") or hypothesis.get("text") or ""),
        "category": str(hypothesis.get("category") or ""),
        "posterior": round(posterior_value, 4),
        "support": [str(item) for item in support] if isinstance(support, (list, tuple)) else [],
        "rule_ids": [str(item) for item in (hypothesis.get("rule_ids") or [])],
    }


def _base_bundle() -> dict[str, Any]:
    """统一的基础字段（所有模式 + fallback 都有，方便消费方稳定取字段）。"""
    return {
        "engine": "dah.reason",
        "mode": "auto",
        "question": "",
        "category": "",
        "hypotheses": [],
        "minimal_diagnoses": [],
        "evidence_chain": [],
        "contradictions": [],
        "pending_checks": [],
        "next_probe": {},
        "confidence": 0.0,
        "confidence_basis": "",
        "risks": [],
        "gaps": [],
        "findings": [],
        "decision": None,
        "heuristic": None,
        "rules_fired": [],
        "conclusions": [],
        "text": "",
        "elapsed_ms": 0,
        "engine_error": "",
    }


def _engine_view_dict(result: Any) -> dict[str, Any]:
    """ReasoningResultView → dict（兼容 to_dict / dict-like）。"""
    if hasattr(result, "to_dict"):
        data = result.to_dict()
    elif isinstance(result, dict):
        data = dict(result)
    else:
        data = {key: getattr(result, key) for key in ("hypotheses", "confidence") if hasattr(result, key)}
    return data if isinstance(data, dict) else {}


def _render_engine_text(view: Any, data: dict[str, Any]) -> str:
    text = str(data.get("text") or "").strip()
    if text:
        return text
    try:
        from .. import reason as reason_engine

        return str(reason_engine.render_reasoning(view)).strip()
    except Exception:  # noqa: BLE001 - 渲染失败用兜底摘要
        return f"推理完成（mode={data.get('mode') or '?'}，置信度 {data.get('confidence') or 0:.2f}）"


def _analyze_bundle(text: str, *, mode: str, question: str = "") -> dict[str, Any]:
    """failure/auto/impact：analyze_text 真引擎。"""
    from .. import reason as reason_engine

    kind = mode if mode in ("auto", "failure", "impact") else "auto"
    view = reason_engine.analyze_text(text, kind=kind, question=question or text[:120])
    data = _engine_view_dict(view)
    risks = risk_findings(text)
    gaps = open_gaps(text) + [str(item) for item in (data.get("pending_checks") or [])]
    hypotheses = [
        _brief_hypothesis(item)
        for item in (data.get("hypotheses") or [])[:MAX_HYPOTHESES]
    ]
    bundle = _base_bundle()
    bundle.update(
        {
            "engine": "dah.reason",
            "mode": mode,
            "engine_mode": str(data.get("mode") or kind),
            "question": str(data.get("question") or question or text[:300]),
            "category": str(data.get("category") or ""),
            "hypotheses": hypotheses,
            "minimal_diagnoses": list(data.get("minimal_diagnoses") or []),
            "evidence_chain": [str(item) for item in (data.get("evidence_chain") or [])],
            "contradictions": [str(item) for item in (data.get("contradictions") or [])],
            "pending_checks": [str(item) for item in (data.get("pending_checks") or [])],
            "next_probe": data.get("next_probe") if isinstance(data.get("next_probe"), dict) else {},
            "confidence": float(data.get("confidence") or 0.0),
            "confidence_basis": "engine_posterior",
            "risks": risks,
            "gaps": _dedupe(gaps),
            "rules_fired": [str(item) for item in (data.get("rules_fired") or [])],
            "conclusions": list(data.get("conclusions") or []),
            "text": _render_engine_text(view, data),
        }
    )
    return bundle


def _spec_bundle(spec_text: str) -> dict[str, Any]:
    """spec：critique_spec 规格评审。"""
    from .. import reason as reason_engine

    critique = reason_engine.critique_spec(spec_text)
    if not isinstance(critique, dict):
        critique = dict(critique)
    findings = list(critique.get("findings") or [])
    score = critique.get("score")
    try:
        score_value = float(score)
    except (TypeError, ValueError):
        score_value = 0.0
    gaps = [
        str(item.get("suggestion") or item.get("rule_id") or "")
        for item in findings
        if str(item.get("severity") or "") in ("高", "中")
    ]
    bundle = _base_bundle()
    bundle.update(
        {
            "engine": "dah.reason",
            "mode": "spec",
            "question": spec_text[:300],
            "category": "spec",
            "confidence": round(max(0.0, min(1.0, score_value / 100.0)), 3),
            "confidence_basis": "critique_score（规格质量分/100）",
            "risks": risk_findings(spec_text),
            "gaps": _dedupe([item for item in gaps if item]),
            "findings": findings,
            "score": score,
            "stats": critique.get("stats") or {},
            "ok": bool(critique.get("ok")),
            "text": str(critique.get("text") or critique.get("summary") or "").strip(),
        }
    )
    return bundle


def _risk_bundle(plan_payload: Any) -> dict[str, Any]:
    """risk：risk_register 计划风险登记（RPN 降序）。"""
    from .. import reason as reason_engine

    register = reason_engine.risk_register(plan_payload)
    rows: list[dict[str, Any]] = []
    if isinstance(register, dict):
        rows = [dict(item) for item in (register.get("risks") or [])]
    else:
        rows = [dict(item) if isinstance(item, dict) else {"description": str(item)} for item in register]
    ranked = sorted(
        rows,
        key=lambda item: (-float(item.get("rpn") or 0), str(item.get("risk_id") or "")),
    )
    top_risks = ranked[:MAX_TOP_RISKS]
    lines = [f"风险登记：共 {len(rows)} 条风险"]
    for item in top_risks:
        lines.append(
            f"- [{item.get('risk_id', '?')}] {item.get('description', '')}"
            f"（RPN {item.get('rpn', '?')}，缓解：{item.get('mitigation', '')[:80]}）"
        )
    bundle = _base_bundle()
    bundle.update(
        {
            "engine": "dah.reason",
            "mode": "risk",
            "question": json.dumps(plan_payload, ensure_ascii=False, default=str)[:300],
            "category": "risk",
            "confidence": 1.0 if rows else 0.0,
            "confidence_basis": "register_completeness（是否产出风险登记，不是概率）",
            "risks": ranked,
            "top_risks": top_risks,
            "gaps": [str(item.get("rule_id") or "") for item in ranked if not item.get("mitigation")],
            "text": "\n".join(lines),
        }
    )
    return bundle


def _decision_bundle(
    options: Sequence[Any],
    criteria: Sequence[str],
    weights: dict[str, float] | None,
    *,
    question_text: str = "",
) -> dict[str, Any]:
    """decision：rank_options 多准则决策；无准则时给启发式初判（显式标注）。"""
    from .. import reason as reason_engine

    # **只有一个选项**时不算决策：rank_options 会把唯一选项当赢家（"A 胜出"），
    # 等于把回显包装成裁决（第 46 轮实测）。
    if len(options) < 2:
        bundle = _base_bundle()
        bundle.update(
            {
                "engine": "dah.reason",
                "mode": "decision",
                "question": question_text[:300],
                "category": "decision_error",
                "confidence": 0.0,
                "confidence_basis": "选项少于 2 个，无法比较",
                "risks": risk_findings(question_text),
                "decision": None,
                "heuristic": None,
                "gaps": [f"只收到 {len(options)} 个选项：决策至少要 2 个"],
                "text": (
                    "决策无法判定：至少需要 2 个选项才能比较。\n"
                    "- 传 options=[{...}, {...}]（每个带准则分数），或说明想要对比哪几个方案"
                ),
            }
        )
        return bundle

    # **没有任何数值分数时不许排**：rank_options 在零分数下仍会给出赢家
    # （加权和全 0、TOPSIS 全 0.5、combined 全 0.25，于是按输入顺序宣布第一个胜出，
    # 还标 robust=True）。那是凭空气给确定性建议（第 46 轮实测）。
    has_scores = False
    for item in options:
        if isinstance(item, Mapping):
            nested = item.get("scores")
            if isinstance(nested, Mapping) and any(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for value in nested.values()
            ):
                has_scores = True
                break
            if any(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for key, value in item.items()
                if key not in {"name", "option", "id", "meta", "note", "desc", "description"}
            ):
                has_scores = True
                break
    if not has_scores:
        # 不调用 rank_options（零分数下它会按输入顺序宣布赢家并标 robust=True，那是假的）；
        # 但保留**显式标注的关键词初判**：这是既有能力（"缺准则/数值分时给 heuristic_winner"），
        # 只要说清"不是引擎裁决"就不算过度承诺。
        heuristic = _score_options(
            [_option_label(item) for item in options], question_text, risk_findings(question_text)
        )
        bundle = _base_bundle()
        if heuristic and heuristic.get("winner"):
            bundle.update(
                {
                    "engine": "dah.reason",
                    "mode": "decision",
                    "question": question_text[:300],
                    "category": "decision",
                    "confidence": 0.0,
                    "confidence_basis": "启发式初判（没有数值分数，不能算确定性裁决）",
                    "risks": risk_findings(question_text),
                    "decision": {
                        "winner": "",
                        "robust": False,
                        "heuristic_winner": heuristic["winner"],
                        "heuristic_options": heuristic["options"],
                        "note": "选项没有数值分数：下面只是关键词初判，不是 rank_options 的裁决",
                    },
                    "heuristic": heuristic,
                    "gaps": ["选项里没有任何数值分数：无法做多准则排序"],
                    "text": (
                        f"决策初判（非引擎裁决）：{heuristic['winner']} —— 关键词启发式，不是加权评分结果。\n"
                        "- 要真排序，请给每个选项补数值分数：options=[{\"name\":\"A\",\"成本\":9,\"风险\":2}]，"
                        "criteria=[\"成本\",\"风险\"]，weights={\"成本\":0.7,\"风险\":0.3}"
                    ),
                }
            )
            return bundle
        bundle.update(
            {
                "engine": "dah.reason",
                "mode": "decision",
                "question": question_text[:300],
                "category": "decision_error",
                "confidence": 0.0,
                "confidence_basis": "没有数值分数，无法排序",
                "risks": risk_findings(question_text),
                "decision": None,
                "heuristic": None,
                "gaps": ["选项里没有任何数值分数：不能凭名字排出优劣"],
                "text": (
                    "决策无法判定：选项里没有任何数值分数。\n"
                    "- 正确写法：options=[{\"name\":\"A\",\"成本\":9,\"风险\":2},"
                    "{\"name\":\"B\",\"成本\":4,\"风险\":8}]，criteria=[\"成本\",\"风险\"]，"
                    "weights={\"成本\":0.7,\"风险\":0.3}\n"
                    "- 也可把分数单独放在 params.scores={\"A\":{\"成本\":9}}（会自动合并进选项）"
                ),
            }
        )
        return bundle

    ranked = reason_engine.rank_options(
        list(options), list(criteria) or None, weights=weights or None
    )
    decision = ranked.to_dict() if hasattr(ranked, "to_dict") else dict(ranked)
    heuristic = None
    if not decision.get("winner"):
        heuristic = _score_options(
            [_option_label(item) for item in options], question_text, risk_findings(question_text)
        )
        if heuristic:
            decision["heuristic_winner"] = heuristic["winner"]
            decision["heuristic_options"] = heuristic["options"]
            decision["note"] = "引擎判定缺少评价准则/数值分；heuristic_winner 仅为关键词初判"
    winner = str(decision.get("winner") or (heuristic or {}).get("winner") or "")
    robust = bool(decision.get("robust"))
    confidence = 0.85 if (winner and robust) else (0.55 if winner else 0.0)
    lines = [f"决策结论：{winner or '无法判定'}（robust={robust}）"]
    for item in (decision.get("rationale") or [])[:5]:
        lines.append(f"- {item}")
    if heuristic:
        lines.append("- 注意：该结论来自启发式初判（引擎缺少评价准则），不是 rank_options 的裁决")
    bundle = _base_bundle()
    bundle.update(
        {
            "engine": "dah.reason",
            "mode": "decision",
            "question": question_text[:300],
            "category": "decision",
            "confidence": confidence,
            "confidence_basis": "robustness（0.85=稳健赢家 / 0.55=有赢家但不够稳健 / 0=无法判定）",
            "risks": risk_findings(question_text),
            "decision": decision,
            "heuristic": heuristic,
            "text": "\n".join(lines),
        }
    )
    return bundle


def _fallback_bundle(
    *, text: str, mode: str, options: Sequence[Any], error: str
) -> dict[str, Any]:
    """引擎不可用时的确定性启发式兜底（显式 engine="fallback"）。"""
    risks = risk_findings(text)
    gaps = open_gaps(text)
    heuristic = None
    decision: dict[str, Any] | None = None
    if options:
        heuristic = _score_options([_option_label(item) for item in options], text, risks)
        if heuristic:
            decision = {
                "error": "engine_fallback",
                "heuristic_winner": heuristic["winner"],
                "heuristic_options": heuristic["options"],
            }
    lines = [f"推理引擎不可用，已降级为确定性启发式（mode={mode}）：{error}"]
    if risks:
        lines.append("风险扫描：" + "；".join(f"[{item['rule']}]{item['keyword']}" for item in risks[:5]))
    if gaps:
        lines.append("待确认/缺口：" + "；".join(gaps[:5]))
    if heuristic:
        lines.append(f"启发式初判：{heuristic['winner']}")
    bundle = _base_bundle()
    bundle.update(
        {
            "engine": "fallback",
            "mode": mode,
            "question": text[:300],
            "confidence": round(min(0.5, 0.15 + 0.05 * len(risks) + 0.05 * len(gaps)), 3),
            "confidence_basis": "heuristic_rule_hits（降级模式，非引擎结论）",
            "risks": risks,
            "gaps": gaps,
            "decision": decision,
            "heuristic": heuristic,
            "engine_error": error,
            "text": "\n".join(lines),
        }
    )
    return bundle


def _dedupe(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def reason_bundle(
    text: str = "",
    mode: str = "auto",
    options: Any = None,
    criteria: Any = None,
    weights: Any = None,
    spec: str = "",
    plan: Any = None,
    scores: Any = None,
) -> dict[str, Any]:
    """MCP `reason` 工具的统一适配入口（真实引擎优先，显式降级）。

    参数：
        text     待分析文本（失败/日志/方案/规格/计划 JSON 均可）
        mode     auto | failure | decision | spec | risk | impact
        options  决策候选：数组（字符串或 {"name","scores"} 对象）或 JSON 字符串
        criteria 评价准则名（数组），weights {准则: 数值}
        spec     mode=spec 的规格文本（缺省回退 text）
        plan     mode=risk 的计划对象（缺省把 text 当 JSON 解析）

    返回：统一 bundle dict（engine/mode/hypotheses/.../text）；引擎异常时
    ``engine="fallback"`` 并带 ``engine_error``。
    """
    started = time.perf_counter()
    resolved_mode = _normalize_mode(mode)
    text = str(text or "").strip()
    spec_text = str(spec or "").strip() or text
    options_list = _normalize_options(options)
    criteria_list = _normalize_criteria(criteria)
    weights_map = _normalize_weights(weights)

    # ---- 参数预检：使用错误直接 ValueError（由 MCP server 转 isError），不进 fallback ----
    if resolved_mode == "decision":
        if not options_list and text:
            options_list = _normalize_options(_json_payload(text))
        if not options_list:
            raise ValueError("mode=decision 需要 options（数组或 JSON 文本）")
        # 便利写法：`scores={"A": {"成本": 9}}` —— 引擎只认"分数在 option 里"，
        # 顶层 scores 旧实现被静默忽略（于是零分数也照样排），这里合并进去。
        if isinstance(scores, Mapping) and scores:
            merged: list[Any] = []
            for index, item in enumerate(options_list):
                name = _option_label(item) if not isinstance(item, str) else str(item)
                table = scores.get(name)
                if isinstance(table, Mapping) and table:
                    if isinstance(item, Mapping):
                        merged.append({**dict(table), **{k: v for k, v in item.items()
                                                         if k not in table}})
                    else:
                        merged.append({"name": name or f"option{index + 1}", **dict(table)})
                else:
                    merged.append(item)
            options_list = merged
    plan_payload = plan
    if resolved_mode == "risk" and plan_payload is None:
        if not (text or spec_text):
            raise ValueError("mode=risk 需要 plan（对象/数组）或 JSON 文本")
        plan_payload = _json_payload(text or spec_text)
    if resolved_mode == "spec" and not spec_text:
        raise ValueError("mode=spec 需要 spec 或 text")
    if resolved_mode in ("failure", "impact") and not text:
        raise ValueError(f"mode={resolved_mode} 需要 text")

    engine_error = ""
    try:
        if resolved_mode == "decision":
            bundle = _decision_bundle(
                options_list, criteria_list, weights_map, question_text=text
            )
        elif resolved_mode == "spec":
            bundle = _spec_bundle(spec_text)
        elif resolved_mode == "risk":
            bundle = _risk_bundle(plan_payload)
        else:
            bundle = _analyze_bundle(text, mode=resolved_mode)
    except Exception as exc:  # noqa: BLE001 - 引擎异常 → 显式降级，不阻断会话
        engine_error = f"{type(exc).__name__}: {exc}"
        bundle = _fallback_bundle(
            text=text or spec_text,
            mode=resolved_mode,
            options=options_list,
            error=engine_error,
        )

    # auto/failure/impact 同时带了 options：附一份决策分析（向后兼容旧行为）
    if resolved_mode in ("auto", "failure", "impact") and options_list:
        if bundle.get("engine") == "dah.reason":
            try:
                extra = _decision_bundle(
                    options_list, criteria_list, weights_map, question_text=text
                )
                bundle["decision"] = extra.get("decision")
                bundle["heuristic"] = extra.get("heuristic")
            except Exception as exc:  # noqa: BLE001
                bundle["decision"] = {"error": f"{type(exc).__name__}: {exc}"}
        else:
            heuristic = _score_options(
                [_option_label(item) for item in options_list], text, bundle.get("risks") or []
            )
            bundle["heuristic"] = heuristic
            bundle["decision"] = (
                {
                    "error": "engine_fallback",
                    "heuristic_winner": heuristic["winner"],
                    "heuristic_options": heuristic["options"],
                }
                if heuristic
                else None
            )

    bundle["mode"] = resolved_mode
    bundle["engine_error"] = engine_error
    bundle["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    bundle["text"] = _clip_text(str(bundle.get("text") or ""))
    return bundle


def _clip_text(text: str) -> str:
    """限制返回文本长度，避免异常长报告撑爆上下文。"""
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[: MAX_TEXT_CHARS - 20] + "\n…（已截断）"


__all__ = [
    "MAX_HYPOTHESES",
    "reason_bundle",
    "risk_findings",
    "open_gaps",
]
