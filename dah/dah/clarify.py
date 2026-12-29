"""② 澄清循环 + 规格确认书（OWNED BY teammate: front-half）。

接口契约（不得改签名）：
    questions_for(intent, *, spec=None, limit=5) -> list[ClarificationQuestion]
    answer_defaults(questions, answers) -> dict[str, str]
    build_spec(goal, answers=None, *, intent=None, blueprint=None) -> SpecDoc
    render_questions(questions) -> str
    merge_spec(spec, answers) -> SpecDoc

要求与实现：
- 问题模板库 `TEMPLATES` 覆盖 DIMENSIONS 六维，每维 >=2 个模板（问题/为什么问/选项/默认值/base_voi）；
- VoI 确定性打分：缺失度 × 维度影响面 × 意图加权 × 可回答性，四舍五入到 3 位小数；
- questions_for 不重复问已知信息（spec 已有该维信息则跳过），按 VoI 降序、limit 截断；
- build_spec 从 goal + answers 确定性抽取 hard_constraints/success_criteria/scope/acceptance
  （markdown 章节优先，其次句子规则；关键字段最少各 1 条，避免空规格）；
- blueprint（dict 或 Blueprint）原样挂到 spec.blueprint，project_key 取 blueprint["name"]；
  同时把 blueprint 派生的 files/interfaces/cli_lines/dependencies 写入 SpecDoc 动态属性，
  供 spec.to_markdown 与 scaffold 计划使用（不改 Lead 拥有的 schemas.py）；
- render_questions 纯模板拼装；merge_spec 返回新对象（不改入参，version+1，冻结态回退 draft）；
- 同一输入两次调用输出一致（除 spec_id / created_at）。
"""

from __future__ import annotations

import re
from typing import Any

from . import spec as spec_mod
from .intent import DIMENSION_LABELS, normalize_goal
from .schemas import DIMENSIONS, Blueprint, ClarificationQuestion, IntentResult, SpecDoc

#: 维度影响面（VoI 权重）
_IMPACT: dict[str, float] = {
    "purpose": 1.0,
    "scope": 0.95,
    "success": 0.9,
    "constraints": 0.8,
    "environment": 0.7,
    "io": 0.75,
}

#: 意图类型对维度权重的微调
_TYPE_BOOST: dict[str, dict[str, float]] = {
    "build_project": {"scope": 1.1, "success": 1.1, "io": 1.05, "environment": 1.0},
    "modify_code": {"scope": 1.1, "io": 1.1, "success": 1.0},
    "debug": {"io": 1.2, "purpose": 1.1},
    "plan": {"scope": 1.15, "success": 1.1},
    "analyze": {"io": 1.15, "success": 1.1, "scope": 1.0},
    "explain": {"purpose": 1.1, "scope": 1.0},
    "qa": {"purpose": 1.1},
    "unknown": {"purpose": 1.2, "scope": 1.1},
}

#: 模板库：dimension -> [模板]（每个维度 >=2 条）
TEMPLATES: dict[str, list[dict[str, Any]]] = {
    "purpose": [
        {
            "question": "「{goal}」最终要交付什么形态？（可运行项目 / 代码修改 / 数据结论 / 报告）",
            "why": "交付形态决定后续生成与验收方式",
            "options": ["可运行项目", "代码修改", "数据结论", "分析报告"],
            "default": "可运行项目",
            "base_voi": 0.98,
            "required": True,
            "when": ["unknown", "build_project", "modify_code"],
        },
        {
            "question": "这个需求要解决的具体问题是什么？请用一句话说明目标。",
            "why": "目标不清时后续所有维度都无法验证",
            "options": [],
            "default": "按需求描述完成目标",
            "base_voi": 0.95,
            "required": True,
            "when": [],
        },
    ],
    "constraints": [
        {
            "question": "有哪些硬约束必须遵守？（依赖限制 / Python 版本 / 不能使用的库 / 时间或预算上限）",
            "why": "硬约束决定实现方案与验收边界，事后无法补救",
            "options": ["仅标准库", "允许第三方依赖", "指定 Python 版本", "离线运行"],
            "default": "仅标准库（未声明第三方依赖）",
            "base_voi": 0.85,
            "required": False,
            "when": ["build_project", "modify_code"],
        },
        {
            "question": "必须保持不变的行为或接口有哪些？（例如：现有接口签名、输出格式、数据文件位置）",
            "why": "避免改一处坏一片；回归边界要可验证",
            "options": ["保持接口签名", "保持输出格式", "保持文件位置", "无特殊要求"],
            "default": "保持现有接口与输出不变",
            "base_voi": 0.8,
            "required": False,
            "when": ["modify_code", "debug"],
        },
    ],
    "success": [
        {
            "question": "怎样算完成？请给出可验证的成功标准（例如：pytest 全绿、命令退出码 0、输出指定格式）。",
            "why": "没有可验证标准的任务无法判定完成，门禁也无从检查",
            "options": ["pytest 全绿", "--help 退出码 0", "输出格式符合样例", "人工验收"],
            "default": "pytest 全绿且入口 --help 退出码为 0",
            "base_voi": 0.95,
            "required": True,
            "when": ["build_project", "modify_code", "debug", "analyze"],
        },
        {
            "question": "验收时最关键的 1~3 个检查点是什么？",
            "why": "验收点直接变成计划的 verify 任务与门禁检查",
            "options": [],
            "default": "编译通过 + 测试通过 + 入口可运行",
            "base_voi": 0.9,
            "required": True,
            "when": ["plan", "build_project"],
        },
    ],
    "scope": [
        {
            "question": "范围包括哪些功能/文件？哪些明确不做？",
            "why": "范围不清会导致交付偏离或无限扩张",
            "options": ["按需求描述的功能", "按目录结构文件清单", "仅最小可用版本"],
            "default": "按需求描述与目录结构为准",
            "base_voi": 0.92,
            "required": True,
            "when": ["build_project", "modify_code", "plan"],
        },
        {
            "question": "这次要改/交付的具体文件或模块是哪些？",
            "why": "文件级范围决定任务 DAG 与契约覆盖",
            "options": [],
            "default": "按契约文件清单",
            "base_voi": 0.88,
            "required": True,
            "when": [],
        },
    ],
    "io": [
        {
            "question": "输入输出是什么形式？（输入来源/数据格式、输出文件或命令/界面）",
            "why": "输入输出形态决定数据存储、参数解析与测试写法",
            "options": ["命令行参数 + 文件", "命令行参数 + 终端输出", "文件导入导出", "HTTP 接口"],
            "default": "命令行参数输入，终端输出",
            "base_voi": 0.82,
            "required": True,
            "when": ["analyze", "build_project"],
        },
        {
            "question": "请提供完整报错信息与复现步骤（命令 + 输出 + 相关代码位置）。",
            "why": "没有现象与复现信息只能猜，无法定位",
            "options": [],
            "default": "复现命令 + 完整 traceback",
            "base_voi": 0.9,
            "required": True,
            "when": ["debug"],
        },
    ],
    "environment": [
        {
            "question": "运行环境是什么？（操作系统 / Python 版本 / 可用依赖 / 是否离线）",
            "why": "环境决定依赖声明与 cleanroom 终验配置",
            "options": ["本机 Python 3 + 标准库", "允许 pip 安装依赖", "离线环境", "临时 venv"],
            "default": "本机 Python 3，仅标准库",
            "base_voi": 0.75,
            "required": False,
            "when": ["build_project", "debug"],
        },
        {
            "question": "项目数据文件放在哪里？（文件名/目录/是否已存在样例数据）",
            "why": "数据位置影响运行说明与缺失文件的兜底策略",
            "options": ["当前目录固定文件名", "命令行参数传入", "使用内置样例数据"],
            "default": "当前目录固定文件名，缺失按空集合处理",
            "base_voi": 0.7,
            "required": False,
            "when": ["analyze", "build_project"],
        },
    ],
}

#: 维度提问顺序（影响面从大到小；用于同 VoI 时的稳定排序）
_ASK_ORDER: tuple[str, ...] = ("purpose", "scope", "success", "constraints", "io", "environment")

#: answers 键名 -> 维度（支持中文/英文/问题 qid 前缀）
_ANSWER_DIM_KEYS: dict[str, str] = {
    "purpose": "purpose",
    "目的": "purpose",
    "goal": "purpose",
    "目标": "purpose",
    "constraints": "constraints",
    "constraint": "constraints",
    "硬约束": "constraints",
    "约束": "constraints",
    "success": "success",
    "success_criteria": "success",
    "成功标准": "success",
    "验收": "success",
    "scope": "scope",
    "范围": "scope",
    "scope_in": "scope",
    "scope_out": "scope",
    "范围外": "scope",
    "io": "io",
    "输入输出": "io",
    "input_output": "io",
    "environment": "environment",
    "env": "environment",
    "环境": "environment",
    "依赖": "environment",
    "acceptance": "acceptance",
    "验收标准": "acceptance",
    "验收项": "acceptance",
    "expected_result": "expected_result",
    "预期结果": "expected_result",
}

#: 句子级抽取规则
_CONSTRAINT_HINT_RE = re.compile(
    r"(?:必须|不能|禁止|不得|不要|仅|只用|只使用|只依赖|限制|不超过|至少|最多|兼容|保持不变"
    r"|标准库|离线|无第三方|不引入|版本|python\s*3|py3|字数|预算|时限|截止)"
)
_SUCCESS_HINT_RE = re.compile(
    r"(?:验收|成功|通过|测试|可运行|能运行|能跑|退出码|正确|一致|覆盖|全绿|满足|达到|断言)"
)
_SCOPE_HINT_RE = re.compile(r"(?:支持|包括|包含|功能|模块|页面|接口|命令|子命令|文件|目录|字段|流程)")
_SCOPE_OUT_HINT_RE = re.compile(r"(?:不需要|不要|不包含|不做|不涉及|范围外|暂不|排除|无需)")
_ENV_HINT_RE = re.compile(
    r"(?:python\s*3|python\s*\d|py3|标准库|离线|无网络|windows|linux|macos|venv|依赖|第三方|pip|docker)", re.I
)
_STDLIB_RE = re.compile(r"(?:仅使用|只用|仅依赖|只依赖)?\s*(?:python\s*)?标准库|无第三方|不引入第三方", re.I)

_MAX_LIST_ITEMS = 12


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------
def questions_for(
    intent: IntentResult, *, spec: SpecDoc | None = None, limit: int = 5
) -> list[ClarificationQuestion]:
    """按 VoI 降序返回需要用户确认的问题（不重复问 spec 已知信息）。"""
    intent = _coerce_intent(intent)
    spec_doc = _coerce_spec(spec)
    max_count = _clamp_limit(limit)
    if max_count <= 0:
        return []

    covered = _covered_dimensions(spec_doc)
    unknown = intent.intent_type in ("", "unknown")
    if not intent.clear and unknown:
        questions = [_make_question("purpose", 0, intent, goal=_goal_clip(intent), force=True)]
        questions.extend(
            _make_question(dim, index, intent, goal=_goal_clip(intent))
            for index, dim in enumerate(_ASK_ORDER)
            if dim in intent.missing and dim not in covered and dim != "purpose"
        )
        return _rank(questions, max_count)

    dimensions = [dim for dim in _ASK_ORDER if dim in intent.missing and dim not in covered]
    if not dimensions and not intent.clear:
        dimensions = [dim for dim in _ASK_ORDER if dim not in covered][:2]
    questions = [
        _make_question(dim, index, intent, goal=_goal_clip(intent)) for index, dim in enumerate(dimensions)
    ]
    if not questions and not intent.clear:
        questions = [_make_question("purpose", 0, intent, goal=_goal_clip(intent), force=True)]
    return _rank(questions, max_count)


def answer_defaults(
    questions: list[ClarificationQuestion], answers: dict[str, str] | None = None
) -> dict[str, str]:
    """为每个问题给出答案：用户已答 > 模板默认值 > 待确认（确定性、不抛异常）。"""
    provided = {str(key): str(value) for key, value in (answers or {}).items()}
    result: dict[str, str] = {}
    for question in questions or []:
        if not isinstance(question, ClarificationQuestion):
            question = _coerce_question(question)
        value = ""
        for key in (question.qid, question.dimension, question.qid.removeprefix("q_"), DIMENSION_LABELS.get(question.dimension, "")):
            if key and str(provided.get(key, "")).strip():
                value = str(provided[key]).strip()
                break
        if not value:
            value = question.default or "（待确认）"
        result[question.qid or f"q_{question.dimension}"] = value
    return result


def build_spec(
    goal: str,
    answers: dict[str, str] | None = None,
    *,
    intent: IntentResult | None = None,
    blueprint: dict[str, Any] | None = None,
) -> SpecDoc:
    """由 goal + answers 确定性生成 SpecDoc（关键字段最少 1 条；挂 blueprint 原样）。"""
    goal_text = _as_text(goal)
    answer_map = _clean_answers(answers)
    script = _coerce_intent(intent)

    base = spec_mod.from_markdown(goal_text) if _looks_like_markdown(goal_text) else SpecDoc()
    blueprint_dict = _coerce_blueprint(blueprint) or (base.blueprint if isinstance(base.blueprint, dict) else None)

    goal_value = base.goal or normalize_goal(goal_text) or goal_text.strip()
    if script.normalized_goal and not goal_value:
        goal_value = script.normalized_goal

    constraints = list(base.hard_constraints)
    success = list(base.success_criteria)
    acceptance = list(base.acceptance)
    scope_in = list(base.scope_in)
    scope_out = list(base.scope_out)
    assumptions = list(base.assumptions)
    interfaces = list(getattr(base, "interfaces", []) or [])
    files = list(getattr(base, "files", []) or [])
    cli_lines = list(getattr(base, "cli_lines", []) or [])
    dependencies = list(getattr(base, "dependencies", []) or [])
    stdlib_only = bool(getattr(base, "stdlib_only", False))
    expected_result = base.expected_result

    # 1) answers 覆盖：按维度键把用户答案并进对应字段
    _apply_answers(answer_map, constraints, success, acceptance, scope_in, scope_out, assumptions)
    if answer_map.get("expected_result") and not expected_result:
        expected_result = answer_map["expected_result"]

    # 2) 非 markdown 的自然语言：句子级规则抽取
    if not _looks_like_markdown(goal_text):
        _extract_from_sentences(goal_text, constraints, success, scope_in, scope_out, assumptions)
        if not expected_result:
            success_hit = next((item for item in success if item), "")
            expected_result = success_hit or f"完成目标：{goal_value}"[:400]

    # 3) blueprint 派生：文件/接口/命令/依赖/验收
    if isinstance(blueprint_dict, dict):
        modules = blueprint_dict.get("modules")
        if isinstance(modules, dict) and modules:
            files = [str(path) for path in modules]
            if not scope_in:
                scope_in = [f"交付文件：{', '.join(files[:_MAX_LIST_ITEMS])}"]
        if not interfaces:
            raw_interfaces = blueprint_dict.get("interfaces")
            if isinstance(raw_interfaces, list):
                interfaces = [str(item) for item in raw_interfaces if str(item).strip()]
        cli = blueprint_dict.get("cli") if isinstance(blueprint_dict.get("cli"), dict) else {}
        if not cli_lines and cli:
            entry = str(cli.get("entry") or "main.py")
            commands = [str(item) for item in (cli.get("commands") or []) if str(item).strip()]
            cli_lines = [f"python {entry} --help"]
            cli_lines.extend(f"python {entry} {command} --help" for command in commands[:_MAX_LIST_ITEMS])
        declared_deps = blueprint_dict.get("dependencies")
        if isinstance(declared_deps, list) and declared_deps:
            dependencies = [str(item) for item in declared_deps if str(item).strip()]
        raw_acceptance = blueprint_dict.get("acceptance")
        if isinstance(raw_acceptance, list) and raw_acceptance:
            acceptance = _merge_items(acceptance, [str(item) for item in raw_acceptance if str(item).strip()])
        text_pool = " ".join([goal_value, " ".join(constraints), " ".join(getattr(base, "dependencies", []) or [])])
        stdlib_only = stdlib_only or bool(_STDLIB_RE.search(text_pool))

    # 4) 最少 1 条兜底（不允许空规格）
    if not constraints:
        constraints = _fallback_constraints(stdlib_only, dependencies, files)
    if not success:
        success = _fallback_success(blueprint_dict, cli_lines, files)
    if not acceptance:
        acceptance = list(success)
        acceptance = _merge_items(acceptance, _baseline_acceptance(files, cli_lines))
    if not scope_in:
        scope_in = _fallback_scope(files, cli_lines)
    if not acceptance and success:
        acceptance = list(success)
    if not assumptions:
        assumptions = _fallback_assumptions(stdlib_only)
    if not expected_result:
        expected_result = f"完成目标：{goal_value}"[:400]

    spec = SpecDoc(
        project_key=_project_key(blueprint_dict, base, goal_value),
        goal=goal_value.strip(),
        expected_result=expected_result.strip(),
        hard_constraints=_merge_items([], constraints),
        success_criteria=_merge_items([], success),
        scope_in=_merge_items([], scope_in),
        scope_out=_merge_items([], scope_out),
        acceptance=_merge_items([], acceptance),
        assumptions=_merge_items([], assumptions),
        answers=answer_map,
        blueprint=blueprint_dict,
        status="draft",
        version=1,
        source="auto",
    )
    # 动态属性：供 spec.to_markdown / scaffold 计划使用
    spec.files = _normalize_files(files)
    spec.interfaces = _merge_items([], interfaces)
    spec.cli_lines = _merge_items([], cli_lines)
    spec.dependencies = _merge_items([], dependencies)
    spec.stdlib_only = bool(stdlib_only)
    return spec


def render_questions(questions: list[ClarificationQuestion]) -> str:
    """把问题列表渲染成可读文本（无问题返回空串）。"""
    if not questions:
        return ""
    lines = ["请确认以下信息（按重要性排序）："]
    for index, question in enumerate(questions, start=1):
        question = _coerce_question(question)
        label = DIMENSION_LABELS.get(question.dimension, question.dimension)
        lines.append(f"{index}. [{label}] {question.question}")
        if question.why:
            lines.append(f"   为什么问：{question.why}")
        if question.options:
            lines.append("   可选：" + " / ".join(question.options))
        if question.default:
            lines.append(f"   默认：{question.default}")
    return "\n".join(lines)


def merge_spec(spec: SpecDoc, answers: dict[str, str]) -> SpecDoc:
    """把新答案并入规格：返回新 SpecDoc（version+1，冻结态回退 draft，不改入参）。"""
    base = _coerce_spec(spec)
    cleaned = _clean_answers(answers)
    merged = dict(base.answers)
    merged.update(cleaned)

    rebuilt = build_spec(base.goal or base.expected_result, merged, blueprint=base.blueprint)
    merged_obj = SpecDoc.from_dict(base.to_dict())
    merged_obj.spec_id = base.spec_id
    merged_obj.created_at = base.created_at
    merged_obj.project_key = base.project_key or rebuilt.project_key
    merged_obj.expected_result = rebuilt.expected_result
    merged_obj.hard_constraints = list(rebuilt.hard_constraints)
    merged_obj.success_criteria = list(rebuilt.success_criteria)
    merged_obj.scope_in = list(rebuilt.scope_in)
    merged_obj.scope_out = list(rebuilt.scope_out)
    merged_obj.acceptance = list(rebuilt.acceptance)
    merged_obj.assumptions = list(rebuilt.assumptions)
    merged_obj.blueprint = rebuilt.blueprint if rebuilt.blueprint is not None else base.blueprint
    merged_obj.answers = dict(sorted(merged.items()))
    merged_obj.version = max(1, int(base.version)) + 1
    merged_obj.status = "draft" if base.status == "frozen" else base.status
    for name in ("files", "interfaces", "cli_lines", "dependencies", "stdlib_only"):
        if hasattr(rebuilt, name):
            setattr(merged_obj, name, getattr(rebuilt, name))
    return merged_obj


# ---------------------------------------------------------------------------
# 内部实现
# ---------------------------------------------------------------------------
def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 5
    return max(0, min(8, value))


def _coerce_intent(value: Any) -> IntentResult:
    if isinstance(value, IntentResult):
        return value
    if isinstance(value, dict):
        try:
            return IntentResult.from_dict(value)
        except (TypeError, ValueError):
            return IntentResult()
    return IntentResult()


def _coerce_spec(value: Any) -> SpecDoc:
    if isinstance(value, SpecDoc):
        return value
    if isinstance(value, dict):
        try:
            return SpecDoc.from_dict(value)
        except (TypeError, ValueError):
            return SpecDoc()
    return SpecDoc()


def _coerce_question(value: Any) -> ClarificationQuestion:
    if isinstance(value, ClarificationQuestion):
        return value
    if isinstance(value, dict):
        try:
            return ClarificationQuestion.from_dict(value)
        except (TypeError, ValueError):
            return ClarificationQuestion()
    return ClarificationQuestion()


def _coerce_blueprint(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Blueprint):
        try:
            return value.to_dict()
        except (TypeError, ValueError):
            return None
    if isinstance(value, dict):
        return dict(value)
    return None


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def _clean_answers(answers: dict[str, str] | None) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in (answers or {}).items():
        text = str(value).strip() if value is not None else ""
        if text:
            cleaned[str(key).strip()] = text
    return dict(sorted(cleaned.items()))


def _looks_like_markdown(text: str) -> bool:
    return "\n## " in text or text.strip().startswith("# ")


def _goal_clip(intent: IntentResult) -> str:
    goal = (intent.normalized_goal or "").strip()
    if not goal:
        return "这个需求"
    return goal[:36] + ("…" if len(goal) > 36 else "")


def _covered_dimensions(spec: SpecDoc) -> set[str]:
    covered: set[str] = set()
    if spec.hard_constraints:
        covered.add("constraints")
    if spec.success_criteria or spec.acceptance:
        covered.add("success")
    if spec.scope_in or spec.scope_out:
        covered.add("scope")
    if spec.expected_result:
        covered.add("purpose")
    blueprint = spec.blueprint if isinstance(spec.blueprint, dict) else {}
    modules = blueprint.get("modules")
    if isinstance(modules, dict) and modules:
        covered.add("io")
        covered.add("scope")
    if getattr(spec, "files", None) or getattr(spec, "cli_lines", None):
        covered.add("io")
    if blueprint.get("dependencies") or getattr(spec, "stdlib_only", False) or getattr(spec, "dependencies", None):
        covered.add("environment")
    return covered


def _make_question(
    dimension: str, index: int, intent: IntentResult, *, goal: str, force: bool = False
) -> ClarificationQuestion:
    templates = TEMPLATES.get(dimension) or TEMPLATES["purpose"]
    chosen: dict[str, Any] = templates[0]
    for template in templates:
        when = template.get("when") or []
        if intent.intent_type in when:
            chosen = template
            break
    base_index = templates.index(chosen) + 1
    question_text = str(chosen.get("question") or "").replace("{goal}", goal)
    voi = _score_voi(dimension, float(chosen.get("base_voi", 0.7)), intent, force=force)
    return ClarificationQuestion(
        qid=f"q_{dimension}_{base_index}",
        dimension=dimension,
        question=question_text,
        why=str(chosen.get("why") or ""),
        voi=voi,
        options=[str(item) for item in (chosen.get("options") or [])],
        default=str(chosen.get("default") or ""),
        required=bool(chosen.get("required", False)),
    )


def _score_voi(dimension: str, base: float, intent: IntentResult, *, force: bool = False) -> float:
    impact = _IMPACT.get(dimension, 0.7)
    boost = _TYPE_BOOST.get(intent.intent_type, {}).get(dimension, 1.0)
    missing_factor = 1.0 if (dimension in intent.missing or force) else 0.6
    answerability = 0.95 if intent.confidence < 0.6 else 1.0
    value = base * impact * boost * missing_factor * answerability
    return round(max(0.0, min(1.0, value)), 3)


def _rank(questions: list[ClarificationQuestion], limit: int) -> list[ClarificationQuestion]:
    order = {dim: index for index, dim in enumerate(_ASK_ORDER)}
    ranked = sorted(
        questions,
        key=lambda item: (-item.voi, order.get(item.dimension, 9), item.qid),
    )
    seen: set[str] = set()
    result: list[ClarificationQuestion] = []
    for question in ranked:
        if question.qid in seen:
            continue
        seen.add(question.qid)
        result.append(question)
        if len(result) >= limit:
            break
    return result


def _split_items(text: str) -> list[str]:
    items: list[str] = []
    for chunk in re.split(r"[；;\n]+", text or ""):
        item = chunk.strip().strip("`").strip()
        item = re.sub(r"^(?:[-*+•]|\d+[.、)])\s*", "", item).strip()
        if item:
            items.append(item[:160])
    return items


def _merge_items(target: list[str], extra: list[str]) -> list[str]:
    merged = list(target)
    for item in extra:
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in merged:
            merged.append(cleaned)
    return merged[:_MAX_LIST_ITEMS]


def _apply_answers(
    answer_map: dict[str, str],
    constraints: list[str],
    success: list[str],
    acceptance: list[str],
    scope_in: list[str],
    scope_out: list[str],
    assumptions: list[str],
) -> None:
    for key, value in answer_map.items():
        if not value:
            continue
        target = _answer_target(key)
        if target == "constraints":
            constraints.extend(_split_items(value))
        elif target == "success":
            success.extend(_split_items(value))
            acceptance.extend(_split_items(value))
        elif target == "scope":
            for item in _split_items(value):
                if re.search(r"(?:范围外|不包含|不做|不涉及|排除)", item):
                    cleaned = re.sub(r"^(?:范围外|不包含|不做|不涉及|排除)\s*[：:]\s*", "", item).strip()
                    if cleaned:
                        scope_out.append(cleaned)
                else:
                    scope_in.append(re.sub(r"^范围内\s*[：:]\s*", "", item).strip() or item)
        elif target == "scope_out":
            scope_out.extend(_split_items(value))
        elif target == "environment":
            assumptions.extend(f"运行环境：{item}" for item in _split_items(value))
        elif target == "acceptance":
            acceptance.extend(_split_items(value))
        elif target == "purpose":
            assumptions.append(f"目的：{value}")
        elif target == "io":
            # 第 48 轮修：`io`（输入输出）原来**没有分支**，答案只躺在 metadata 里被静默丢弃，
            # 于是规格的「范围」仍是同义反复「完成目标中描述的全部功能」。
            scope_in.extend(_split_items(value))
            acceptance.extend(_split_items(value))
        elif target == "expected_result":
            # 同理：`_answer_target` 会返回 expected_result，但这里没有分支 → `expected=...` 被吞。
            success.extend(_split_items(value))
            acceptance.extend(_split_items(value))


def _answer_target(key: str) -> str:
    lowered = str(key or "").strip().lower()
    for token in (lowered, lowered.removeprefix("q_"), re.sub(r"^q_([a-z]+)_\d+$", r"\1", lowered)):
        if token in _ANSWER_DIM_KEYS:
            return _ANSWER_DIM_KEYS[token]
    if "scope_out" in lowered or "不做" in lowered or "排除" in lowered:
        return "scope_out"
    for needle, target in (
        ("constraint", "constraints"),
        ("约束", "constraints"),
        ("success", "success"),
        ("标准", "success"),
        ("accept", "acceptance"),
        ("验收", "acceptance"),
        ("scope", "scope"),
        ("范围", "scope"),
        ("environment", "environment"),
        ("env", "environment"),
        ("环境", "environment"),
        ("依赖", "environment"),
        ("purpose", "purpose"),
        ("目的", "purpose"),
        ("expected", "expected_result"),
        ("预期", "expected_result"),
        # 第 48 轮补：输入输出维度原来没有映射，`io=...` 的答案只进 metadata 被静默丢弃。
        ("io", "io"),
        ("input", "io"),
        ("output", "io"),
        ("输入输出", "io"),
        ("输入", "io"),
        ("输出", "io"),
    ):
        if needle in lowered:
            return target
    return ""


def _extract_from_sentences(
    text: str,
    constraints: list[str],
    success: list[str],
    scope_in: list[str],
    scope_out: list[str],
    assumptions: list[str],
) -> None:
    sentences = [item.strip() for item in re.split(r"[。；;！!\n]+", text or "") if item.strip()]
    for sentence in sentences:
        clipped = sentence[:160]
        if _SCOPE_OUT_HINT_RE.search(sentence):
            scope_out.append(_strip_soft_prefix(clipped))
            continue
        if _CONSTRAINT_HINT_RE.search(sentence):
            constraints.append(clipped)
        if _SUCCESS_HINT_RE.search(sentence):
            success.append(clipped)
        if _SCOPE_HINT_RE.search(sentence):
            scope_in.append(clipped)
        if _ENV_HINT_RE.search(sentence):
            assumptions.append(f"环境线索：{clipped}")


def _strip_soft_prefix(text: str) -> str:
    return re.sub(r"^(?:帮我|请|麻烦|另外|同时|并且|还有)\s*", "", text.strip())


def _project_key(blueprint: dict[str, Any] | None, base: SpecDoc, goal: str) -> str:
    if isinstance(blueprint, dict):
        name = str(blueprint.get("name") or "").strip()
        if name:
            return name[:80]
    if base.project_key:
        return base.project_key
    cleaned = normalize_goal(goal)
    match = re.match(r"^([A-Za-z][A-Za-z0-9_.-]{2,39})\b", cleaned)
    if match:
        return match.group(1)
    return ""


def _fallback_constraints(
    stdlib_only: bool, dependencies: list[str], files: list[str]
) -> list[str]:
    if dependencies:
        return [f"依赖限制：{', '.join(dependencies[:_MAX_LIST_ITEMS])}（不得额外引入未声明依赖）"]
    if stdlib_only:
        return ["仅使用标准库（不引入第三方运行时依赖）"]
    if files:
        return ["遵循 SPEC 声明的目录结构与公开接口，不擅自增删交付文件"]
    return ["按目标描述实现，不引入未声明的外部依赖"]


def _fallback_success(
    blueprint: dict[str, Any] | None, cli_lines: list[str], files: list[str]
) -> list[str]:
    if isinstance(blueprint, dict):
        declared = blueprint.get("acceptance")
        if isinstance(declared, list) and declared:
            return [str(item) for item in declared if str(item).strip()][:_MAX_LIST_ITEMS]
    # 第 48 轮：原来默认给「交付物符合目标描述且可运行」——一句同义反复，看着像成功标准
    # 其实什么也没约束。改成显式"未明确"，让下游 deliver 与人都看得见这个缺口。
    success = ["未明确：需补充可验证的成功标准（如命令退出码 0 / pytest 全绿 / 输出格式）"]
    success.extend(_baseline_acceptance(files, cli_lines))
    return success[:_MAX_LIST_ITEMS]


def _baseline_acceptance(files: list[str], cli_lines: list[str]) -> list[str]:
    checks: list[str] = []
    if any(str(path).endswith(".py") for path in files):
        checks.append("所有 Python 文件通过编译（python -m py_compile / compileall）")
    if cli_lines:
        checks.append(f"入口可启动：{cli_lines[0]} 退出码为 0")
    if any("test" in str(path).lower() for path in files):
        checks.append("pytest 全部用例通过")
    return checks


def _fallback_scope(files: list[str], cli_lines: list[str]) -> list[str]:
    if files:
        return [f"交付文件：{', '.join(files[:_MAX_LIST_ITEMS])}"]
    if cli_lines:
        return [f"CLI 命令：{', '.join(cli_lines[:_MAX_LIST_ITEMS])}"]
    # 同 48 轮：原来给「完成目标中描述的全部功能」——目标本身若是一句空话，这句就是同义反复。
    return ["未明确：需补充交付文件 / CLI 命令 / 输入输出形态"]


def _fallback_assumptions(stdlib_only: bool) -> list[str]:
    if stdlib_only:
        return ["运行环境：Python 3，仅标准库，无第三方依赖"]
    return ["运行环境：本机 Python 3 解释器（未声明其他限制）"]


def _normalize_files(files: list[str]) -> list[str]:
    normalized: list[str] = []
    for path in files:
        value = str(path or "").strip().replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        if value and ".." not in value.split("/") and value not in normalized:
            normalized.append(value)
    return normalized


__all__ = [
    "TEMPLATES",
    "answer_defaults",
    "build_spec",
    "merge_spec",
    "questions_for",
    "render_questions",
]
