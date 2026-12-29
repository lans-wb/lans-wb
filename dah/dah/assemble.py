"""⑤ 输出组装层：模板 + 槽位，只组装不推理（OWNED BY teammate: knowledge）。

接口：
    delivery_report(result: ProjectResult, *, spec=None, evidence=None, directives=None) -> str
    diagnosis_report(diag: Diagnosis, *, context: str = "") -> str
    clarification_prompt(questions, *, goal="") -> str
    qa_answer(question, evidence, *, max_chars=2000) -> str
    check_claims(text: str, evidence_ids: list[str]) -> list[str]   # 返回疑似无证据断言

硬性要求：
- 输出只允许使用传入的结构化字段与 evidence，禁止新增事实/推测性断言；
- 每个结论后附证据引用（如 [ev-xxxx] 或 [gate:milestone:1]）；
- check_claims 用确定性规则（数字/路径/因果词/完成声明）找出无对应 evidence 的句子；
- 模板输出稳定（同输入同输出），可被测试断言；
- 中文、简洁、先结论后依据；失败时明确写“未完成 + 原因 + 下一步”，不粉饰。

证据引用约定：
- `[ev-xxx]` / `[ev_xxx]`：来自 Evidence.evidence_id（check_claims 必须能在传入的 evidence_ids 里找到）；
- `[gate:kind:seq]` / `[gate:kind]`：来自门禁报告的结构化引用（结构化事实，不是模型断言）；
- `[spec:xxx]`：来自 SpecDoc.spec_id 的需求引用。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

from .diagnose import CATEGORY_CN
from .schemas import (
    AssemblyDirective,
    ClarificationQuestion,
    Diagnosis,
    Evidence,
    GateSummary,
    ProjectResult,
    SpecDoc,
)
from .util import clip, normalize_space, unique

__all__ = [
    "check_claims",
    "clarification_prompt",
    "delivery_report",
    "diagnosis_report",
    "qa_answer",
]

_GATE_STATUS_CN = {
    "passed": "通过",
    "ok": "通过",
    "success": "通过",
    "failed": "未通过",
    "error": "错误",
    "blocked": "阻塞",
    "skipped": "跳过",
    "unknown": "未知",
}

_DIMENSION_CN = {
    "purpose": "目的",
    "constraints": "硬约束",
    "success": "成功标准",
    "scope": "范围",
    "io": "输入输出",
    "environment": "环境",
}


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _gate_passed(gate: GateSummary) -> bool:
    return str(gate.status or "").lower() in ("passed", "ok", "success", "done")


def _gate_ref(gate: GateSummary) -> str:
    kind = str(gate.kind or "milestone")
    seq = gate.milestone_seq
    return f"[gate:{kind}:{seq}]" if seq not in (None, "") else f"[gate:{kind}]"


def _as_result(result: ProjectResult | dict[str, Any] | Any) -> ProjectResult:
    if isinstance(result, ProjectResult):
        return result
    if isinstance(result, dict):
        return ProjectResult.from_dict(result)
    return ProjectResult()


def _as_spec(spec: SpecDoc | dict[str, Any] | None) -> SpecDoc | None:
    if spec is None:
        return None
    if isinstance(spec, SpecDoc):
        return spec
    if isinstance(spec, dict):
        return SpecDoc.from_dict(spec)
    return None


def _as_directive(directives: AssemblyDirective | dict[str, Any] | None) -> AssemblyDirective:
    if directives is None:
        return AssemblyDirective()
    if isinstance(directives, AssemblyDirective):
        return directives
    if isinstance(directives, dict):
        return AssemblyDirective.from_dict(directives)
    return AssemblyDirective()


def _as_evidence(evidence: Sequence[Any] | Any | None) -> list[Evidence]:
    """把 Evidence / dict / list 归一化成 Evidence 列表（非法项丢弃，不抛异常）。"""

    if evidence is None:
        return []
    if isinstance(evidence, (Evidence, dict)):
        items: list[Any] = [evidence]
    elif isinstance(evidence, (list, tuple)):
        items = list(evidence)
    else:
        return []
    result: list[Evidence] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, Evidence):
            entry = item
        elif isinstance(item, dict):
            entry = Evidence.from_dict(item)
        else:
            continue
        if not entry.evidence_id:
            continue
        if entry.evidence_id in seen:
            continue
        seen.add(entry.evidence_id)
        result.append(entry)
    return result


def _as_questions(questions: Any) -> list[ClarificationQuestion]:
    if questions is None:
        return []
    if isinstance(questions, (ClarificationQuestion, dict, str)):
        items: list[Any] = [questions]
    elif isinstance(questions, (list, tuple)):
        items = list(questions)
    else:
        return []
    result: list[ClarificationQuestion] = []
    for item in items:
        if isinstance(item, ClarificationQuestion):
            question = item
        elif isinstance(item, str):
            question = ClarificationQuestion(question=item.strip())
        elif isinstance(item, dict):
            question = ClarificationQuestion.from_dict(item)
        else:
            continue
        if question.question.strip():
            result.append(question)
    return result


def _truncate(text: str, limit: int) -> str:
    """按字符预算截断（在行边界截断并显式标注，绝不静默丢内容）。"""

    safe_limit = max(1, int(limit or 1))
    if len(text) <= safe_limit:
        return text
    marker = f"\n\n（输出已按 {safe_limit} 字预算截断）"
    room = max(0, safe_limit - len(marker))
    if room <= 0:
        return text[:safe_limit]
    head = text[:room]
    cut = head.rfind("\n")
    if cut > safe_limit // 3:
        head = head[:cut]
    return head + marker


def _apply_forbidden(text: str, forbidden: Iterable[str]) -> str:
    tokens = [str(token).strip().lower() for token in forbidden if str(token).strip()]
    if not tokens:
        return text
    kept: list[str] = []
    for line in text.splitlines():
        lowered = line.lower()
        if any(token in lowered for token in tokens):
            continue
        kept.append(line)
    return "\n".join(kept)


def _render_directives(text: str, directive: AssemblyDirective) -> str:
    """应用 directives：must_include 补空节、forbidden 过滤行、max_chars 预算截断。"""

    text = _apply_forbidden(text, directive.forbidden or [])
    additions: list[str] = []
    for key in directive.must_include or []:
        target = str(key).strip()
        if not target:
            continue
        if target not in text:
            additions.append(f"\n\n## {target}\n（无结构化数据）")
    budget = max(1, int(directive.max_chars or 4000))
    additions_text = "".join(additions)
    text = _truncate(text, max(1, budget - len(additions_text)))
    result = text + additions_text
    if len(result) > budget:  # 兜底：预算极小时以硬截断为准
        result = _truncate(result, budget)
    return result


# ---------------------------------------------------------------------------
# ① 交付报告
# ---------------------------------------------------------------------------
def _failure_reason(result: ProjectResult) -> str:
    failed_gates = [gate for gate in result.gates if not _gate_passed(gate)]
    for gate in failed_gates:
        detail = normalize_space(gate.detail or "")
        category = str(gate.attribution_category or "").strip()
        reason = detail or (f"归因类别 {category}" if category else f"{gate.kind} 门禁未通过")
        return f"{gate.kind} 门禁未通过：{reason}"
    if result.open_debts:
        debt = result.open_debts[0]
        if isinstance(debt, dict):
            detail = str(debt.get("detail") or debt.get("category") or debt.get("kind") or "").strip()
            if detail:
                return f"存在遗留债务：{detail}"
    if result.next_actions:
        return "未达到验收标准（见下一步动作）"
    return "门禁未通过或状态未确认"


def _delivery_conclusion(result: ProjectResult) -> str:
    status = str(result.status or "unknown").lower()
    passed_gates = [gate for gate in result.gates if _gate_passed(gate)]
    failed_gates = [gate for gate in result.gates if not _gate_passed(gate)]
    refs = " ".join(_gate_ref(gate) for gate in passed_gates)

    if status == "success":
        if not result.gates:
            return "状态标记为 success，但没有门禁记录可佐证，不能据此宣称完成（需补跑门禁）"
        return f"已完成：{len(passed_gates)} 道门禁通过 {refs}".rstrip()
    if status == "failed":
        reason = _failure_reason(result)
        citation = " ".join(_gate_ref(gate) for gate in failed_gates)
        tail = f" {citation}" if citation else ""
        return f"未完成：{reason}{tail}"
    if status == "partial":
        reason = _failure_reason(result)
        return f"部分完成：{reason}"
    return "状态未知：缺少门禁结论，不能宣称完成"


def _file_citation_map(evidence: list[Evidence]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for item in evidence:
        for supported in list(item.supports or []) + [item.content or ""]:
            text = str(supported or "")
            for token in re.findall(r"[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.[A-Za-z0-9]{1,6}", text):
                normalized = token.replace("\\", "/")
                mapping.setdefault(normalized, [])
                if item.evidence_id not in mapping[normalized]:
                    mapping[normalized].append(item.evidence_id)
    return mapping


def _spec_section(spec: SpecDoc) -> str:
    lines = [f"## 需求依据 [spec:{spec.spec_id}]"]
    if spec.goal:
        lines.append(f"- 目标：{spec.goal}")
    if spec.expected_result:
        lines.append(f"- 预期结果：{spec.expected_result}")
    if spec.hard_constraints:
        lines.append(f"- 硬约束：{'；'.join(spec.hard_constraints)}")
    if spec.success_criteria:
        lines.append(f"- 成功标准：{'；'.join(spec.success_criteria)}")
    if spec.scope_out:
        lines.append(f"- 范围外：{'；'.join(spec.scope_out)}")
    if len(lines) == 1:
        lines.append("（规格确认书无目标/标准字段）")
    return "\n".join(lines)


def delivery_report(
    result: ProjectResult,
    *,
    spec: SpecDoc | dict[str, Any] | None = None,
    evidence: Sequence[Evidence] | Evidence | dict[str, Any] | None = None,
    directives: AssemblyDirective | dict[str, Any] | None = None,
) -> str:
    """把 ProjectResult 组装成交付报告（只使用结构化字段 + evidence，不新增事实）。"""

    result_obj = _as_result(result)
    spec_obj = _as_spec(spec)
    directive = _as_directive(directives)
    evidence_list = _as_evidence(evidence)
    evidence_length = 200 if "详细" in str(directive.tone or "") else 120
    file_map = _file_citation_map(evidence_list)

    project_key = result_obj.project_key or "未命名项目"
    sections: list[str] = []

    header = [
        f"# 交付报告：{project_key}",
        f"状态：{result_obj.status or 'unknown'}"
        f"｜阶段：{result_obj.phase or '未知'}"
        f"｜修复轮次：{int(result_obj.repairs or 0)}",
        f"结论：{_delivery_conclusion(result_obj)}",
    ]
    sections.append("\n".join(header))

    if spec_obj is not None:
        sections.append(_spec_section(spec_obj))

    files = unique(str(path) for path in result_obj.files_written if str(path).strip())
    # 门禁证据若带 supports=["delivery"]，可作为「交付物存在」的聚合证据引用。
    delivery_citations = [
        item.evidence_id for item in evidence_list if "delivery" in (item.supports or [])
    ][:2]
    file_lines = ["## 交付物"]
    if files:
        for path in files:
            specific = file_map.get(path.replace("\\", "/"), [])[:3]
            citations = "".join(f"[{ev_id}]" for ev_id in (specific or delivery_citations))
            file_lines.append(f"- {path}" + (f" {citations}" if citations else ""))
    else:
        file_lines.append("（无文件写入记录）")
    sections.append("\n".join(file_lines))

    gates = list(result_obj.gates)
    gate_lines = ["## 门禁验收"]
    if gates:
        for gate in gates:
            passed = _gate_passed(gate)
            status_cn = _GATE_STATUS_CN.get(str(gate.status or "unknown").lower(), str(gate.status or "unknown"))
            detail = normalize_space(gate.detail or "")
            failed_checks = "；".join(str(item) for item in (gate.failed_checks or []))
            line = f"- {'✅' if passed else '❌'} {gate.kind}"
            if gate.milestone_seq not in (None, ""):
                line += f" L{gate.milestone_seq}"
            line += f"：{status_cn}"
            if detail:
                line += f"（{clip(detail, 160)}）"
            elif failed_checks:
                line += f"（失败检查：{clip(failed_checks, 160)}）"
            line += f" {_gate_ref(gate)}"
            gate_lines.append(line)
    else:
        gate_lines.append("（无门禁记录）")
    sections.append("\n".join(gate_lines))

    debts = [item for item in result_obj.open_debts if isinstance(item, dict)]
    debt_lines = ["## 遗留债务"]
    if debts:
        for debt in debts:
            kind = str(debt.get("kind") or "debt")
            category = str(debt.get("category") or "").strip()
            detail = normalize_space(str(debt.get("detail") or ""))
            path = str(debt.get("path") or "").strip()
            label = f"- [{kind}/{category or '未分类'}]"
            line = f"{label} {clip(detail, 200) if detail else '（无 detail）'}"
            if path:
                line += f"（{path}）"
            debt_lines.append(line)
    else:
        debt_lines.append("无（未记录遗留债务）")
    sections.append("\n".join(debt_lines))

    next_actions = unique(str(action).strip() for action in result_obj.next_actions if str(action).strip())
    action_lines = ["## 下一步"]
    if next_actions:
        action_lines.extend(f"{index + 1}. {action}" for index, action in enumerate(next_actions))
    else:
        failed = [gate for gate in gates if not _gate_passed(gate)]
        passed_refs = " ".join(_gate_ref(gate) for gate in gates if _gate_passed(gate))
        if str(result_obj.status or "").lower() == "success":
            if passed_refs:
                action_lines.append(f"无需额外动作（门禁全部通过 {passed_refs}）")
            else:
                action_lines.append("无需额外动作（状态：success）")
        elif failed:
            action_lines.append(
                "按未通过门禁的归因修复后重跑："
                + " ".join(_gate_ref(gate) for gate in failed)
            )
        else:
            action_lines.append("补充门禁记录/验收证据后重跑交付验收（当前无法确认完成）")
    sections.append("\n".join(action_lines))

    evidence_lines = ["## 证据索引"]
    if evidence_list:
        for item in evidence_list:
            source = item.source or item.kind or "evidence"
            body = clip(normalize_space(item.content or ""), evidence_length) or "（无正文）"
            evidence_lines.append(f"- [{item.evidence_id}] {source}：{body}")
    registered = unique(str(item) for item in (result_obj.evidence_ids or []) if str(item).strip())
    pending = [ev_id for ev_id in registered if ev_id not in {item.evidence_id for item in evidence_list}]
    if pending:
        evidence_lines.append(f"- 结果登记的证据 id（未附正文）：{'、'.join(pending)}")
    if not evidence_list and not pending:
        evidence_lines.append("（未提供证据对象）")
    sections.append("\n".join(evidence_lines))

    return _render_directives("\n\n".join(sections), directive)


# ---------------------------------------------------------------------------
# ② 归因报告
# ---------------------------------------------------------------------------
def diagnosis_report(diag: Diagnosis | dict[str, Any], *, context: str = "") -> str:
    """把 Diagnosis 组装成可读的归因报告（只复述 diag 字段，不推断新根因）。"""

    diag_obj = diag if isinstance(diag, Diagnosis) else Diagnosis.from_dict(diag)
    category = str(diag_obj.category or "unknown")
    lines = [
        "# 失败归因报告",
        f"- 类别：{CATEGORY_CN.get(category, category)}（{category}）",
        f"- 置信度：{float(diag_obj.confidence or 0.0):.2f}",
        f"- 结论：{normalize_space(diag_obj.detail or '') or '（未提供结论）'}",
    ]
    if context:
        lines.append(f"- 上下文：{clip(normalize_space(context), 300)}")

    lines.append("\n## 主因候选（按分数降序）")
    candidates = [item for item in (diag_obj.candidates or []) if isinstance(item, dict)]
    if candidates:
        for index, candidate in enumerate(candidates):
            location = str(candidate.get("location") or "（未定位）")
            try:
                score = float(candidate.get("score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            reason = str(candidate.get("reason") or "（无理由）")
            lines.append(f"{index + 1}. {location}（score={score:.2f}）：{reason}")
            support = [str(item) for item in (candidate.get("support") or []) if str(item)]
            contradict = [str(item) for item in (candidate.get("contradict") or []) if str(item)]
            lines.append(f"   - 支持证据：{'、'.join(support) if support else '（无）'}")
            if contradict:
                lines.append(f"   - 反驳信号：{'、'.join(contradict)}")
    else:
        lines.append("（未定位到候选位置：缺少可解析的 traceback/文件信息）")

    lines.append("\n## 证据链")
    chain = [str(item) for item in (diag_obj.evidence_chain or []) if str(item)]
    if chain:
        lines.extend(f"- {item}" for item in chain)
    else:
        lines.append("（无证据链记录）")

    lines.append("\n## 建议动作")
    actions = [str(item) for item in (diag_obj.suggested_actions or []) if str(item)]
    if actions:
        lines.extend(f"{index + 1}. {action}" for index, action in enumerate(actions))
    else:
        lines.append("（无建议动作）")

    lines.append("\n## 待验证假设")
    checks = [str(item) for item in (diag_obj.pending_checks or []) if str(item)]
    if checks:
        lines.extend(f"- {item}" for item in checks)
    else:
        lines.append("（无待验证项）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# ③ 澄清提问
# ---------------------------------------------------------------------------
def clarification_prompt(questions: Any, *, goal: str = "") -> str:
    """把澄清问题组装成一次提问（只复述问题字段，不替用户回答）。"""

    items = _as_questions(questions)
    goal_text = normalize_space(goal or "")
    if not items:
        text = "没有需要澄清的问题，可以开始执行。"
        if goal_text:
            text += f"\n（目标：{goal_text}）"
        return text

    lines = [f"# 开始前需要确认 {len(items)} 个问题", ""]
    if goal_text:
        lines.append(f"目标：{goal_text}")
        lines.append("")
    for index, question in enumerate(items):
        lines.append(f"{index + 1}. {question.question.strip()}")
        dimension = _DIMENSION_CN.get(str(question.dimension or ""), str(question.dimension or "其他"))
        lines.append(f"   - 维度：{dimension}")
        if question.why:
            lines.append(f"   - 为什么问：{normalize_space(question.why)}")
        if question.options:
            options = "；".join(
                f"{chr(65 + offset)}) {option}" for offset, option in enumerate(question.options)
            )
            lines.append(f"   - 可选项：{options}")
        if question.default:
            lines.append(f"   - 默认：{question.default}")
        lines.append(f"   - {'必答' if question.required else '可选'}")
    lines.append("")
    lines.append("请按编号回复；未回答必答项前不会开始执行。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# ④ 问答组装
# ---------------------------------------------------------------------------
def qa_answer(
    question: str,
    evidence: Sequence[Evidence] | Evidence | dict[str, Any] | None,
    *,
    max_chars: int = 2000,
) -> str:
    """用传入证据组装回答：只引用证据原文，不做推断；无证据时明确说无法回答。"""

    question_text = normalize_space(question or "") or "（未提供问题）"
    safe_max = max(1, int(max_chars or 2000))
    items = _as_evidence(evidence)
    if not items:
        return _truncate(
            f"问题：{question_text}\n\n"
            "未找到可用证据，无法回答该问题（不编造内容）。\n"
            "下一步：补充检索/运行验证后重试，或提供带 evidence_id 的证据。",
            safe_max,
        )

    header = f"问题：{question_text}\n\n结论（仅依据下列证据原文，不作推断）：\n"
    reserve = len("来源：\n") + 240
    body_lines: list[str] = []
    omitted = 0
    for index, item in enumerate(items):
        body = clip(normalize_space(item.content or ""), 500) or "（证据无正文，仅登记 id）"
        line = f"{index + 1}. {body} [{item.evidence_id}]\n"
        if len(header) + sum(len(line_text) for line_text in body_lines) + len(line) > safe_max - reserve:
            omitted += 1
            continue
        body_lines.append(line)
    if not body_lines:
        body_lines.append("（证据正文超出字数预算，未展开；仅保留来源索引）\n")

    source_lines = ["来源："]
    for item in items:
        source = item.source or item.kind or "evidence"
        source_lines.append(f"- [{item.evidence_id}] {source}")
    if omitted:
        source_lines.append(f"（另有 {omitted} 条证据因 {safe_max} 字预算未展开）")

    return _truncate(header + "".join(body_lines) + "\n" + "\n".join(source_lines), safe_max)


# ---------------------------------------------------------------------------
# ⑤ 断言核查（确定性规则）
# ---------------------------------------------------------------------------
_ANY_CITATION = re.compile(r"\[((?:ev[-_]|gate:|spec:)[^\]]*)\]")
_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|\.{1,2}[\\/])?[A-Za-z0-9_.\-]+[/\\][A-Za-z0-9_.\-]*\.[A-Za-z0-9]{1,6}"
)
_FILE_EXT_RE = re.compile(
    r"\b[A-Za-z0-9_\-]+\.(?:py|pyw|json|md|txt|csv|db|bat|sh|yml|yaml|toml|cfg|ini|log)\b"
)
_CAUSAL_RE = re.compile(r"因为|由于|因此|所以|导致|使得|引起|造成|因而|从而")
_COMPLETION_RE = re.compile(
    r"已完成|已修复|已通过|已实现|已交付|已生成|已写入|已跑通|成功完成|全部通过|"
    r"测试通过|门禁通过|构建通过|验证通过"
)
_NEGATION_RE = re.compile(r"未完成|未通过|没有完成|尚未|无法|不能|未验证|未跑|失败|未实现|未生成")
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]\s*)?(?:\d+[.、)）]\s*)")
_STRUCTURAL_DIGITS_RE = re.compile(r"\b(?:[LlvVpP]#?\d+|v\d+(?:\.\d+)*|p[0-3]|#\d+|L\d+)\b")
_UNIT_NUMBER_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:个|项|条|次|行|秒|毫秒|ms|s|%|％|元|万|亿|GB|MB|KB|B|倍|"
    r"文件|测试|用例|处|轮|道|层|阶段)"
)
_DECIMAL_RE = re.compile(r"\d+\.\d+")
_MULTI_DIGIT_RE = re.compile(r"\d{2,}")
#: 以动作词开头的句子视为“指令/下一步”，其中的路径不当作事实断言（完成声明仍严查）。
_IMPERATIVE_RE = re.compile(
    r"^(?:修复|重跑|创建|运行|执行|检查|补齐|补充|确认|避免|禁止|保持|隔离|重建|删除|更新|补齐|把|将|请)"
)


def _split_sentences(text: str) -> list[str]:
    """按行+句末标点确定性切句（保留原始顺序）。"""

    sentences: list[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for part in re.split(r"(?<=[。！？!?；;])", stripped):
            chunk = part.strip()
            if chunk:
                sentences.append(chunk)
    return sentences


def _has_meaningful_number(sentence: str) -> bool:
    probe = _LIST_MARKER_RE.sub("", sentence)
    probe = _STRUCTURAL_DIGITS_RE.sub("", probe)
    return bool(
        _UNIT_NUMBER_RE.search(probe) or _DECIMAL_RE.search(probe) or _MULTI_DIGIT_RE.search(probe)
    )


def _has_claim(sentence: str) -> bool:
    """句子是否包含需要证据支撑的断言（数字/路径/因果/完成声明）。"""

    if _has_meaningful_number(sentence):
        return True
    probe = _LIST_MARKER_RE.sub("", sentence).strip()
    imperative = bool(_IMPERATIVE_RE.match(probe))
    if not imperative and (_PATH_RE.search(sentence) or _FILE_EXT_RE.search(sentence)):
        return True
    if _CAUSAL_RE.search(sentence):
        return True
    if _COMPLETION_RE.search(sentence) and not _NEGATION_RE.search(sentence):
        return True
    return False


def _is_supported(sentence: str, evidence_ids: set[str]) -> bool:
    """句子是否带有效引用：ev 必须出现在 evidence_ids，gate/spec 为结构化引用直接认可。"""

    citations = _ANY_CITATION.findall(sentence)
    if not citations:
        return False
    for token in citations:
        if token.startswith("gate:") or token.startswith("spec:"):
            return True
        if token.startswith("ev-") or token.startswith("ev_"):
            if token in evidence_ids:
                return True
            if any(candidate and candidate in token for candidate in evidence_ids):
                return True
    return False


def check_claims(text: str, evidence_ids: list[str]) -> list[str]:
    """找出无对应证据引用的断言句子（数字/路径/因果/完成声明），按出现顺序返回。"""

    ids = {str(item).strip() for item in (evidence_ids or []) if str(item).strip()}
    flagged: list[str] = []
    for sentence in _split_sentences(text):
        if not _has_claim(sentence):
            continue
        if _is_supported(sentence, ids):
            continue
        if sentence not in flagged:
            flagged.append(sentence)
    return flagged
