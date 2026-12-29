"""确定性路由 + 答案组装：把 OpenAI 聊天请求映射到 DAH 本地引擎。

OWNED BY teammate: knowledge（task-18）。**不调用任何 LLM、不联网、不依赖 sidecar**：
每个路由都调用本仓库已有的确定性能力，并把真实返回字段组装成中文 markdown。

路由表（`kind="auto"` 时按此顺序判定；只有文本/结构信号，不做语义猜测）：

| 优先级 | 路由 | 触发信号（最后一条 user 文本） | 调用 |
|---|---|---|---|
| 0 | `title` | **标题生成专用短语**：system 含 `create a concise title` / `session title` 等，或 user 含 `Generate the session title…` | 从人类消息 JSON 里取第一条文本，派生 ≤16 字标题（**无思考步**） |
| 1 | `compact` | user 含 `<conversation>` / `# Conversation` / `## Progress So Far` 等 DSH 压缩标记（或用户明确说“总结/摘要”） | 从已有消息抽要点，不新增事实（**无思考步**） |
| 2 | `knowledge` | 知识型疑问（什么是/为什么/如何/介绍/区别/定义…或带问号），且无动手/强报错/自我能力信号 | `dah.bridge.slm.rag_agent`（本地 RAG，T0/T1/T2）→ 无相关证据时本地 SearXNG 兜底；见 `knowledge.py` |
| 3 | `failure` | Traceback/Exception/Error/ModuleNotFound/ImportError/SyntaxError/报错/异常/失败/崩溃/bug/修一下/exit code | `dah.mcp.tools_reason.reason_bundle(text, mode="failure")` |
| 3.5 | `design`（强） | 设计系统/配色/调色板/界面/美化/字体/风格/颜色/UI/UX | `dah.bridge.design.recommend` + `css_vars`（**先于 spec**，避免「设计系统」里的「系统」误触规格路由） |
| 4 | `spec` | 需求/规格/做一个/开发/实现/功能/验收/项目/工具/系统 | `dah.intent.detect` + `dah.clarify.build_spec` + `dah.spec.validate` |
| 5 | `plan` | 计划/任务拆/里程碑/排期/步骤/DAG | `dah.planner.plan_project`（spec→任务 DAG） |
| 5.5 | `design`（弱） | 仅「设计」二字 | 同强设计 |
| 6 | `lesson` | 经验/教训/复盘/以前/之前/类似/踩坑/反思 | `dah.reflection.LessonStore.recall/stats` |
| 7 | `capability` | 你能做什么/能力/支持什么/怎么用/介绍 | `dah.project.capability_catalog` |
| 8 | `default` | 其它 | 能力边界 + 可复制示例，明确「不是通用 LLM」 |

> ⚠️ 路由判定是**确定性字符串匹配**，不是语义猜测：`title` / `compact` 只认 DSH 内部
> 请求的专用短语（v0.4.1 修复：旧实现只要 system 里出现 "title" 就命中，而 DSH 的系统提示
> 里 MCP 工具说明含 "title/tags/kind/..."，导致每个提问都被当标题生成、原样回显用户的话）。


思考步：`dah.reason.reasoning_thoughts(result)`（failure 路由直接转写引擎结果），
`-brief` 模型或 `reasoning_effort=off` 时不输出思考。

答案约束：
- 全中文 markdown；数字必须来自真实返回字段（同输入同输出，无随机）；
- 总长 ≤`MAX_CONTENT_CHARS`（默认 4000），超长截断并注明；
- 引擎/能力不可用时如实说明（不编造结论）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from . import protocol

__all__ = ["Response", "Responder", "MAX_CONTENT_CHARS", "ROUTE_TABLE"]

#: 答案最大字符数（超过截断并注明）。
MAX_CONTENT_CHARS = 4000
#: 路由表（供 CLI/MCP/文档展示与测试断言）。
ROUTE_TABLE: tuple[str, ...] = (
    "title",
    "compact",
    "failure",
    "design",
    "spec",
    "plan",
    "lesson",
    "capability",
    "knowledge",
    "default",
)

#: 失败类信号（小写匹配）。
_FAILURE_SIGNALS = (
    "traceback",
    "exception",
    "error",
    "modulenotfound",
    "importerror",
    "syntaxerror",
    "报错",
    "异常",
    "失败",
    "崩溃",
    "bug",
    "修一下",
    "exit code",
    "错误",
)
#: 强失败信号：问题句里出现这些时仍优先走失败归因（而不是知识检索）。
_STRONG_FAILURE_SIGNALS = (
    "traceback",
    "exception",
    "modulenotfound",
    "importerror",
    "syntaxerror",
    "exit code",
    "报错",
    "崩溃",
    "caused by",
    "修一下",
)
#: 知识型问题的排除信号：动手任务 / 强报错 / 自我能力询问 → 不交给知识检索。
_KNOWLEDGE_BLOCK_SIGNALS = _STRONG_FAILURE_SIGNALS + (
    "帮我做",
    "做一个",
    "做个",
    "写个",
    "写一个",
    "写一段",
    "生成",
    "实现",
    "开发",
    "改一下",
    "重构",
    "部署",
    "运行",
    "执行",
    "设计一套",
    "设计一个",
    "方案",
    "计划",
    "排期",
    "里程碑",
    "任务拆",
    "你能做什么",
    "你能干嘛",
    "能干什么",
    "你能干什么",
    "你是谁",
    "你叫什么",
    "介绍一下你",
    "介绍下你",
    "介绍你自己",
    "支持什么",
    "怎么用",
    # 经验/复盘类问题：交给 lesson 路由（DAH 的经验库是专门能力）
    "经验库",
    "复盘",
    "教训",
)
_SPEC_SIGNALS = ("需求", "规格", "做一个", "开发", "实现", "功能", "验收", "项目", "工具", "系统")
_PLAN_SIGNALS = ("计划", "任务拆", "里程碑", "排期", "步骤", "dag")
#: 强设计信号：必须在 spec 之前判断（"设计系统" 里的 "系统" 不应触发规格路由）。
_STRONG_DESIGN_SIGNALS = ("设计系统", "配色", "调色板", "界面", "美化", "字体", "风格", "颜色")
#: 弱设计信号（仅 "设计" 等）：留给 spec/plan 之后的兜底。
_DESIGN_SIGNALS = ("设计", "配色", "界面", "美化", "字体", "风格", "颜色")
_LESSON_SIGNALS = ("经验", "教训", "复盘", "以前", "之前", "类似", "踩坑", "反思")
_CAPABILITY_SIGNALS = ("你能做什么", "你能干嘛", "能干什么", "能力", "支持什么", "怎么用", "介绍", "what can you do")
#: 明确的「问你自己」短语：优先走能力路由（先于 spec/plan，避免「怎么用这个工具」被「工具」抢走）。
_CAPABILITY_STRONG_SIGNALS = (
    "你能做什么",
    "你能干嘛",
    "能干什么",
    "你能干什么",
    "你是谁",
    "你叫什么",
    "介绍一下你",
    "介绍下你",
    "介绍你自己",
    "支持什么",
    "怎么用",
)
_UI_UX_RE = re.compile(r"(?<![a-z])(ui|ux)(?![a-z])")

#: DSH 标题生成请求的**专用短语**（v0.4.1：不再用 "title" 单字判定）。
#: 真实 system（session/title-llm-request 可证）：
#: "Create a concise title for an AI coding-assistant session from the supplied human messages."
_TITLE_SYSTEM_SIGNALS = (
    "create a concise title",
    "concise title for an ai coding-assistant session",
    "generate a session title",
    "session title from this json",
    "会话标题",
    "标题生成",
)
_TITLE_USER_SIGNALS = (
    "generate the session title",
    "session title from this json array",
    "human messages:",
)
#: 标题最大长度（DSH 要求约 10 个 CJK 字符；留一点余量）。
_TITLE_MAX_CHARS = 16
#: 派生标题时反复剥离的前缀：问候 → 话语开场 → 请求前缀（顺序有意义，长前缀优先）。
_TITLE_STRIP_PREFIXES: tuple[str, ...] = (
    "你好",
    "您好",
    "嗨",
    "在吗",
    "在么",
    "这样",
    "那么",
    "嗯",
    "诶",
    "呃",
    "就是",
    "然后",
    "另外",
    "还有",
    "请问",
    "请帮忙",
    "请帮我",
    "请",
    "麻烦",
    "帮我",
    "给我",
    "能帮我",
    "你能帮我",
    "可以帮我",
    "我想问一下",
    "想问一下",
    "问一下",
    "我想",
)

#: DSH 会话压缩请求的**结构标记**（真实 user 文本以 `<conversation>` 包裹）。
_COMPACT_USER_MARKERS = (
    "<conversation>",
    "# conversation",
    "## progress so far",
    "## context needed to continue",
    "<previous-summary>",
)
#: 用户明确要求总结时的关键词（多轮对话内才生效）。
_COMPACT_REQUEST_SIGNALS = ("总结", "摘要", "summarize", "summarise", "压缩上下文")


_ROLE_CN = {"user": "用户", "assistant": "助手", "system": "系统", "tool": "工具", "developer": "系统"}
_MAX_THOUGHTS = 30


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _contains_any(haystack: str, needles: Iterable[str]) -> bool:
    return any(needle in haystack for needle in needles)


def _contains_ui_ux(text: str) -> bool:
    return bool(_UI_UX_RE.search(text))


def _category_label(category: str) -> str:
    try:
        from ..diagnose import CATEGORY_CN

        return CATEGORY_CN.get(str(category or ""), str(category or "unknown"))
    except Exception:  # noqa: BLE001 - 诊断层不可用不影响标签展示
        return str(category or "unknown")


def _dedupe_lines(items: Sequence[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


@dataclass
class Response:
    """一次 gateway 响应的内部表示（server 再编码成 SSE/JSON）。"""

    route: str = "default"
    content: str = ""
    thoughts: list[dict[str, str]] = field(default_factory=list)
    model: str = protocol.DEFAULT_MODEL
    meta: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Responder
# ---------------------------------------------------------------------------
class Responder:
    """确定性路由器：OpenAI messages → Response（content + thoughts）。"""

    def __init__(self, *, max_chars: int = MAX_CONTENT_CHARS, knowledge_web: bool = True) -> None:
        self.max_chars = max(200, int(max_chars or MAX_CONTENT_CHARS))
        #: 知识路由是否允许联网兜底（gateway --no-web 时关闭；本地 RAG 仍可用）。
        self.knowledge_web = bool(knowledge_web)

    # ---------------------------------------------------------------- 主流程
    def respond(
        self,
        messages: Any,
        *,
        model: str = protocol.DEFAULT_MODEL,
        reasoning_effort: str = "",
    ) -> Response:
        normalized = protocol.extract_messages(messages)
        user_text = protocol.last_user_text(messages)
        system_prompt = protocol.system_text(messages)
        route, content, thoughts, meta = self._dispatch(normalized, system_prompt, user_text)
        brief = protocol.is_brief(model, reasoning_effort)
        if brief:
            thoughts = []
        response = Response(
            route=route,
            content=self._finalize(content),
            thoughts=[{"title": str(item.get("title") or ""), "detail": str(item.get("detail") or "")} for item in thoughts],
            model=model,
            meta={**meta, "brief": brief, "user_chars": len(user_text)},
        )
        return response

    # ---------------------------------------------------------------- 路由
    def _dispatch(
        self,
        messages: list[dict[str, str]],
        system_prompt: str,
        user_text: str,
    ) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        lowered_system = system_prompt.lower()
        lowered_user = user_text.lower()

        # 0) DSH 内部：标题生成（只认 DSH 标题请求的专用短语，v0.4.1 修复误命中；无思考步）
        if user_text and (
            _contains_any(lowered_system, _TITLE_SYSTEM_SIGNALS)
            or _contains_any(lowered_user, _TITLE_USER_SIGNALS)
        ):
            title = self._derive_title(self._title_source(user_text))
            return "title", title, [], {"engine": "dah.gateway.protocol", "content_chars": len(title)}
        # 1) DSH 内部：会话压缩/摘要（只认 <conversation> 等结构标记；无思考步）
        if user_text and len(messages) >= 2 and self._is_compact_request(lowered_user):
            content, _thought = self._compact(messages)
            return "compact", content, [], {"engine": "dah.gateway.protocol"}

        # 2) 知识型问题：问题形态 + 无动手/强报错信号 → 本地 RAG（+ 可选联网兜底）
        if (
            user_text
            and self._is_knowledge_question(user_text)
            and not _contains_any(lowered_user, _KNOWLEDGE_BLOCK_SIGNALS)
        ):
            return self._knowledge(user_text)

        # 2.5) 明确的「问你自己/怎么用」：直接给能力边界（先于 spec，避免被「工具/系统」抢走）
        if user_text and _contains_any(lowered_user, _CAPABILITY_STRONG_SIGNALS):
            return self._capability()

        # 3~8) 内容路由
        if user_text and _contains_any(lowered_user, _FAILURE_SIGNALS):
            return self._failure(user_text)
        # 强设计信号优先于 spec：「设计系统/配色/调色板/字体…」里的「系统」不触发规格路由
        if user_text and (
            _contains_any(lowered_user, _STRONG_DESIGN_SIGNALS) or _contains_ui_ux(lowered_user)
        ):
            return self._design(user_text)
        if user_text and _contains_any(lowered_user, _SPEC_SIGNALS):
            return self._spec(user_text)
        if user_text and _contains_any(lowered_user, _PLAN_SIGNALS):
            return self._plan(user_text)
        # 弱设计信号（仅「设计」二字）留给 spec/plan 之后兜底
        if user_text and _contains_any(lowered_user, _DESIGN_SIGNALS):
            return self._design(user_text)
        if user_text and _contains_any(lowered_user, _LESSON_SIGNALS):
            return self._lesson(user_text)
        if user_text and _contains_any(lowered_user, _CAPABILITY_SIGNALS):
            return self._capability()

        # 9) 默认：能力边界
        return self._default(bool(user_text))

    # ---------------------------------------------------------------- 内部判定
    @staticmethod
    def _is_compact_request(lowered_user: str) -> bool:
        """DSH 压缩请求的结构标记，或用户明确说「总结/摘要」。"""

        if _contains_any(lowered_user, _COMPACT_USER_MARKERS):
            return True
        return _contains_any(lowered_user, _COMPACT_REQUEST_SIGNALS)

    @staticmethod
    def _is_knowledge_question(text: str) -> bool:
        """知识型问题判定（导入失败等异常不影响网关；判定规则见 knowledge.py）。"""

        try:
            from . import knowledge

            return knowledge.is_knowledge_question(text)
        except Exception:  # noqa: BLE001 - 知识模块不可用时不路由，回退默认边界
            return False

    @staticmethod
    def _title_source(text: str) -> str:
        """从 DSH 标题请求里取出「人类消息」原文。

        DSH 真实请求形如：
            Generate the session title from this JSON array of human messages:
            [{"seq":20,"text":"你好，请问你能干什么"}]
        旧实现直接拿整段指令派生标题 → 标题变成 "Generate the session title fr…"；
        这里解析 JSON，取第一条人类消息文本（解析失败再退回原文）。
        """

        value = str(text or "")
        match = re.search(r"\[\s*\{.*?\}\s*\]", value, re.DOTALL)
        if match:
            try:
                items = json.loads(match.group(0))
            except ValueError:
                items = None
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        candidate = str(item.get("text") or "").strip()
                        if candidate:
                            return candidate
        fallback = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', value)
        if fallback:
            try:
                return str(json.loads(f'"{fallback.group(1)}"')).strip()
            except ValueError:
                return fallback.group(1)
        return value

    # ---------------------------------------------------------------- 各路由
    def _failure(self, text: str) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        try:
            from ..mcp.tools_reason import reason_bundle

            bundle = reason_bundle(text, mode="failure")
        except Exception as exc:  # noqa: BLE001 - 引擎不可用时如实说明，不编造结论
            content = (
                "# 失败归因\n\n"
                f"推理引擎调用失败：{type(exc).__name__}: {exc}\n\n"
                "未生成任何根因结论（不编造）；请检查输入后重试。"
            )
            return (
                "failure",
                content,
                [{"title": "引擎错误", "detail": f"{type(exc).__name__}: {exc}"}],
                {"engine": "dah.reason", "error": str(exc)},
            )

        category = str(bundle.get("category") or "unknown")
        confidence = float(bundle.get("confidence") or 0.0)
        confidence_basis = str(bundle.get("confidence_basis") or "")
        hypotheses = [item for item in (bundle.get("hypotheses") or []) if isinstance(item, dict)]
        minimal = [item for item in (bundle.get("minimal_diagnoses") or []) if isinstance(item, (list, tuple))]
        evidence_chain = [str(item) for item in (bundle.get("evidence_chain") or [])]
        contradictions = [str(item) for item in (bundle.get("contradictions") or [])]
        pending = [str(item) for item in (bundle.get("pending_checks") or [])]
        probe = bundle.get("next_probe") if isinstance(bundle.get("next_probe"), dict) else {}

        lines: list[str] = ["# 失败归因（DAH 确定性推理引擎）"]
        lines.append(
            f"- 引擎：{bundle.get('engine') or 'dah.reason'}；模式：{bundle.get('mode') or 'failure'}；"
            f"命中规则 {len(bundle.get('rules_fired') or [])} 条"
        )
        if bundle.get("engine_error"):
            lines.append(f"- 注意：引擎降级（{bundle['engine_error']}），以下为确定性兜底内容")
        lines.append(f"- 结论类别：{_category_label(category)}（{category}）")
        lines.append(f"- 置信度：{confidence:.3f}（{confidence_basis or 'engine_posterior'}）")

        if hypotheses:
            lines.append("\n## Top 假设（按后验降序）")
            for index, item in enumerate(hypotheses[:3], start=1):
                posterior = float(item.get("posterior") or 0.0)
                support = [str(entry) for entry in (item.get("support") or [])]
                rules = "、".join(str(entry) for entry in (item.get("rule_ids") or []))
                line = (
                    f"{index}. [{item.get('hyp_id') or 'h?'}] {_clip(item.get('claim') or item.get('text'), 160)}"
                    f"（后验 {posterior:.4f}）"
                )
                if support:
                    line += f"；支持：{'、'.join('[' + entry + ']' for entry in support[:6])}"
                if rules:
                    line += f"；规则：{rules}"
                lines.append(line)

        if minimal:
            lines.append("\n## 最小诊断集")
            for index, solution in enumerate(minimal[:3], start=1):
                lines.append(f"{index}. " + " + ".join(f"[{item}]" for item in solution))
        if evidence_chain:
            lines.append("\n## 证据链（前 6 条）")
            lines.extend(f"- {_clip(item, 220)}" for item in evidence_chain[:6])
        if contradictions:
            lines.append("\n## 矛盾与降权")
            lines.extend(f"- {_clip(item, 220)}" for item in contradictions[:5])
        if pending:
            lines.append("\n## 待验证")
            lines.extend(f"- {_clip(item, 220)}" for item in pending[:5])
        if probe.get("action"):
            lines.append("\n## 下一步探针")
            lines.append(
                f"- {_clip(probe.get('action'), 220)}"
                f"（目标类别：{probe.get('target_category') or 'unknown'}；"
                f"期望信息增益：{float(probe.get('expected_information_gain') or 0.0):.3f}）"
            )
            discriminates = [str(item) for item in (probe.get("discriminates") or [])]
            if discriminates:
                lines.append("- 可区分假设：" + "、".join(f"[{item}]" for item in discriminates))
        if not hypotheses and bundle.get("text"):
            lines.append("\n## 引擎输出")
            lines.append(_clip(bundle.get("text"), 1200))

        thoughts = self._failure_thoughts(bundle)
        return (
            "failure",
            "\n".join(lines),
            thoughts,
            {"engine": str(bundle.get("engine") or "dah.reason"), "category": category},
        )

    def _failure_thoughts(self, bundle: dict[str, Any]) -> list[dict[str, str]]:
        """failure 路由的思考步：直接转写 dah.reason.reasoning_thoughts 的真实步骤。"""

        try:
            from ..reason import reasoning_thoughts

            items = reasoning_thoughts(bundle)
        except Exception:  # noqa: BLE001 - 思考转写失败不阻塞回答
            return []
        thoughts: list[dict[str, str]] = []
        for item in items[:_MAX_THOUGHTS]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("kind") or "").strip()
            detail = str(item.get("detail") or "").strip()
            if title or detail:
                thoughts.append({"title": title or "推理步骤", "detail": detail})
        return thoughts

    def _spec(self, text: str) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        try:
            from ..clarify import build_spec
            from ..intent import detect
            from ..spec import validate

            intent = detect(text)
            spec = build_spec(text, intent=intent)
            problems = validate(spec)
        except Exception as exc:  # noqa: BLE001
            content = f"# 规格草稿\n\n规格引擎调用失败：{type(exc).__name__}: {exc}\n（未编造规格内容）"
            return "spec", content, [{"title": "引擎错误", "detail": str(exc)}], {"error": str(exc)}

        goal = str(getattr(spec, "goal", "") or "")
        expected = str(getattr(spec, "expected_result", "") or "")
        constraints = [str(item) for item in (getattr(spec, "hard_constraints", []) or [])]
        success = [str(item) for item in (getattr(spec, "success_criteria", []) or [])]
        acceptance = [str(item) for item in (getattr(spec, "acceptance", []) or [])]
        scope_out = [str(item) for item in (getattr(spec, "scope_out", []) or [])]
        assumptions = [str(item) for item in (getattr(spec, "assumptions", []) or [])]

        lines = ["# 规格草稿（intent → spec，确定性生成）"]
        lines.append(
            f"- 意图：{intent.intent_type}（clear={intent.clear}，置信度 {float(intent.confidence or 0.0):.2f}）"
        )
        lines.append(f"- 目标：{goal or '（未识别）'}")
        if expected:
            lines.append(f"- 预期结果：{expected}")
        lines.append("- 硬约束：" + ("；".join(constraints) or "（无）"))
        lines.append("- 成功标准：" + ("；".join(success) or "（无）"))
        lines.append("- 验收：" + ("；".join(acceptance) or "（无）"))
        if scope_out:
            lines.append("- 范围外：" + "；".join(scope_out))
        if assumptions:
            lines.append("- 假设：" + "；".join(assumptions[:5]))
        missing = [str(item) for item in (getattr(intent, "missing", []) or [])]
        questions = [str(item) for item in (getattr(intent, "questions", []) or [])]
        if missing or questions:
            lines.append("\n## 待澄清")
            for item in missing[:6]:
                lines.append(f"- 缺失维度：{item}")
            for index, question in enumerate(questions[:6], start=1):
                lines.append(f"{index}. {question}")
        if problems:
            lines.append("\n## 规格校验")
            lines.extend(f"- {_clip(item, 200)}" for item in problems[:8])
        else:
            lines.append("\n## 规格校验\n- 未发现阻断性问题")

        thoughts = [
            {
                "title": "意图门控",
                "detail": f"intent_type={intent.intent_type}、clear={intent.clear}、"
                f"confidence={float(intent.confidence or 0.0):.2f}、缺失维度 {len(missing)} 个（intent.detect）",
            },
            {
                "title": "规格草稿",
                "detail": f"目标 1 项、硬约束 {len(constraints)} 条、成功标准 {len(success)} 条、"
                f"验收 {len(acceptance)} 条（clarify.build_spec 字段）",
            },
            {
                "title": "规格校验",
                "detail": f"validate 返回 {len(problems)} 个问题"
                + (f"：{'；'.join(_clip(item, 80) for item in problems[:3])}" if problems else "（无阻断问题）"),
            },
        ]
        return "spec", "\n".join(lines), thoughts, {"engine": "dah.clarify+spec"}

    def _plan(self, text: str) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        try:
            from ..clarify import build_spec
            from ..intent import detect
            from ..planner import plan_project
            from ..spec import validate

            intent = detect(text)
            spec = build_spec(text, intent=intent)
            plan = plan_project(spec)
            problems = validate(spec)
        except Exception as exc:  # noqa: BLE001
            content = f"# 任务计划\n\n计划引擎调用失败：{type(exc).__name__}: {exc}\n（未编造计划内容）"
            return "plan", content, [{"title": "引擎错误", "detail": str(exc)}], {"error": str(exc)}

        tasks = list(getattr(plan, "tasks", []) or [])
        layers = [list(layer) for layer in (getattr(plan, "layers", []) or [])]
        task_map = {str(getattr(task, "task_id", "")): task for task in tasks}
        lines = ["# 任务计划（spec → plan DAG，确定性生成）"]
        lines.append(f"- 计划：{getattr(plan, 'plan_id', '') or '（无）'}")
        lines.append(f"- 任务数：{len(tasks)}；分层数：{len(layers)}；模式：{getattr(plan, 'mode', '') or 'blueprint'}")
        if layers:
            lines.append("\n## 分层")
            for index, layer in enumerate(layers[:6], start=1):
                titles: list[str] = []
                for task_id in layer[:8]:
                    task = task_map.get(str(task_id))
                    if task is None:
                        titles.append(str(task_id))
                    else:
                        titles.append(f"{getattr(task, 'title', '') or task_id}（{len(getattr(task, 'files', []) or [])} 文件）")
                lines.append(f"- L{index}：" + "；".join(titles))
            if len(layers) > 6:
                lines.append(f"- …（其余 {len(layers) - 6} 层已省略）")
        warnings = [str(item) for item in (getattr(plan, "warnings", []) or [])]
        if warnings:
            lines.append("\n## 计划告警")
            lines.extend(f"- {_clip(item, 200)}" for item in warnings[:6])
        if problems:
            lines.append("\n## 规格校验")
            lines.extend(f"- {_clip(item, 200)}" for item in problems[:6])

        thoughts = [
            {
                "title": "意图与规格",
                "detail": f"intent_type={intent.intent_type}；目标：{_clip(getattr(spec, 'goal', ''), 80)}",
            },
            {
                "title": "任务 DAG",
                "detail": f"tasks={len(tasks)}、layers={len(layers)}、warnings={len(warnings)}"
                f"（planner.plan_project 字段）",
            },
        ]
        return "plan", "\n".join(lines), thoughts, {"engine": "dah.planner"}

    def _design(self, text: str) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        try:
            from ..bridge.design import css_vars, recommend

            system = recommend(text)
            css = css_vars(system)
        except Exception as exc:  # noqa: BLE001
            content = f"# 设计系统建议\n\n设计引擎调用失败：{type(exc).__name__}: {exc}\n（未编造设计内容）"
            return "design", content, [{"title": "引擎错误", "detail": str(exc)}], {"error": str(exc)}

        style = system.get("style") if isinstance(system.get("style"), dict) else {}
        palette = system.get("palette") if isinstance(system.get("palette"), dict) else {}
        fonts = system.get("fonts") if isinstance(system.get("fonts"), dict) else {}
        layout = system.get("layout") if isinstance(system.get("layout"), dict) else {}
        tokens = system.get("tokens") if isinstance(system.get("tokens"), dict) else {}
        ux_rules = [item for item in (system.get("ux_rules") or []) if isinstance(item, dict)]

        lines = ["# 设计系统建议（直读离线设计库，无 LLM）"]
        lines.append(f"- 数据来源：{system.get('source') or 'builtin'}（version {system.get('version') or 0}）")
        lines.append(f"- 风格：{style.get('name') or '（未命中）'}")
        if style.get("keywords"):
            lines.append(f"- 风格关键词：{_clip('、'.join(str(item) for item in style['keywords']), 200)}")
        if palette:
            lines.append("\n## 调色板（HEX）")
            lines.extend(f"- {key} = {value}" for key, value in palette.items())
        if fonts:
            lines.append("\n## 字体")
            lines.append(f"- 标题：{fonts.get('heading') or ''}")
            lines.append(f"- 正文：{fonts.get('body') or ''}")
        if tokens:
            lines.append("\n## 设计令牌")
            lines.extend(f"- {key} = {value}" for key, value in tokens.items())
        if layout:
            lines.append("\n## 版式")
            lines.append(
                f"- 落地页模式：{layout.get('landing_pattern') or ''}；区块顺序：{layout.get('section_order') or ''}"
            )
        if ux_rules:
            lines.append("\n## UX 规则（前 4 条）")
            for rule in ux_rules[:4]:
                lines.append(
                    f"- [{rule.get('severity') or ''}] {_clip(rule.get('issue') or '', 120)} → "
                    f"{_clip(rule.get('do') or '', 160)}"
                )
        if css:
            lines.append("\n## CSS 变量")
            lines.append("```css")
            lines.append(_clip(css, 1200))
            lines.append("```")
        if system.get("warning"):
            lines.append(f"\n> 注意：{system['warning']}")

        thoughts = [
            {
                "title": "设计检索",
                "detail": f"命中风格：{style.get('name') or '（未命中）'}；"
                f"source={system.get('source') or 'builtin'}（bridge.design.recommend）",
            },
            {
                "title": "令牌生成",
                "detail": f"palette={len(palette)} 项、tokens={len(tokens)} 项、ux_rules={len(ux_rules)} 条；"
                f"CSS 变量 {len(css)} 字符（css_vars）",
            },
        ]
        return "design", "\n".join(lines), thoughts, {"engine": "dah.bridge.design"}

    def _lesson(self, text: str) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        try:
            from ..reflection import LessonStore

            store = LessonStore()
            try:
                stats = store.stats()
                lessons = store.recall(limit=8)
            finally:
                store.close()
        except Exception as exc:  # noqa: BLE001
            content = f"# 经验库\n\n经验库不可用：{type(exc).__name__}: {exc}\n（未编造经验内容）"
            return "lesson", content, [{"title": "引擎错误", "detail": str(exc)}], {"error": str(exc)}

        rows = [item.to_dict() if hasattr(item, "to_dict") else dict(item) for item in lessons]
        lines = ["# 经验库（失败 → 修复沉淀，非 LLM 生成）"]
        lines.append(
            f"- 统计：total={stats.get('total', 0)}、active={stats.get('active', 0)}、"
            f"deprecated={stats.get('deprecated', 0)}、hits_total={stats.get('hits_total', 0)}"
        )
        if not rows:
            lines.append(
                "\n- 经验库为空：暂无沉淀。项目失败→修复通过后会自动写入本机 data/lessons.db。"
            )
        else:
            lines.append(f"\n## 最近经验（{len(rows)} 条）")
            for index, item in enumerate(rows[:8], start=1):
                lines.append(
                    f"{index}. [{item.get('error_class') or 'unknown'}] {_clip(item.get('signature'), 120)}"
                )
                if item.get("root_cause"):
                    lines.append(f"   - 根因：{_clip(item['root_cause'], 160)}")
                if item.get("fix"):
                    lines.append(f"   - 修复：{_clip(item['fix'], 160)}")
                probe = item.get("probe") if isinstance(item.get("probe"), dict) else {}
                if probe.get("kind") or probe.get("pattern"):
                    lines.append(
                        f"   - 检查项：{probe.get('kind') or ''} {_clip(probe.get('pattern') or '', 100)}"
                    )
        thoughts = [
            {
                "title": "经验检索",
                "detail": f"recall 返回 {len(rows)} 条；stats.total={stats.get('total', 0)}"
                f"（reflection.LessonStore）",
            }
        ]
        return "lesson", "\n".join(lines), thoughts, {"engine": "dah.reflection"}

    def _capability(self) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        try:
            from ..project import capability_catalog

            catalog = capability_catalog()
        except Exception as exc:  # noqa: BLE001
            content = f"# 能力边界\n\n能力目录不可用：{type(exc).__name__}: {exc}"
            return "capability", content, [{"title": "引擎错误", "detail": str(exc)}], {"error": str(exc)}

        can = [str(item) for item in (catalog.get("can_deliver") or [])]
        cannot = [str(item) for item in (catalog.get("cannot_deliver") or [])]
        lines = ["# DAH 能力边界（诚实声明）", f"## 能确定性交付（{len(can)} 项，前 8 项）"]
        lines.extend(f"- {_clip(item, 180)}" for item in can[:8])
        lines.append(f"\n## 不能交付（{len(cannot)} 项）")
        lines.extend(f"- {_clip(item, 180)}" for item in cannot[:6])
        reasoning = catalog.get("reasoning") if isinstance(catalog.get("reasoning"), dict) else {}
        if reasoning:
            lines.append("\n## 推理/思考能力")
            if reasoning.get("engine"):
                lines.append(f"- 引擎：{reasoning['engine']}")
            if reasoning.get("boundary"):
                lines.append(f"- 边界：{reasoning['boundary']}")
        lines.append("\n> 想要开放域问答/创作/闲聊，请切回 LLM 模型；DAH 只做证据可达的确定性工作。")
        thoughts = [
            {
                "title": "能力目录",
                "detail": f"can_deliver={len(can)} 条、cannot_deliver={len(cannot)} 条"
                f"（project.capability_catalog）",
            }
        ]
        return "capability", "\n".join(lines), thoughts, {"engine": "dah.project"}

    def _knowledge(self, text: str) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        """知识型问答：本地 RAG（T0/T1/T2）+ 可选联网兜底，答案带出处。"""

        try:
            from . import knowledge
        except Exception as exc:  # noqa: BLE001 - 模块不可用时如实说明
            content = f"# 知识检索不可用\n\n检索模块导入失败：{type(exc).__name__}: {exc}\n（未编造答案）"
            return "knowledge", content, [{"title": "检索错误", "detail": str(exc)}], {"engine": "dah.gateway.knowledge", "error": str(exc)}
        try:
            result = knowledge.answer(text, use_web=self.knowledge_web)
        except Exception as exc:  # noqa: BLE001
            content = f"# 知识检索失败\n\n检索过程异常：{type(exc).__name__}: {exc}\n（未编造答案）"
            return "knowledge", content, [{"title": "检索错误", "detail": str(exc)}], {"engine": "dah.gateway.knowledge", "error": str(exc)}
        return (
            "knowledge",
            str(result.get("content") or ""),
            [
                {"title": str(item.get("title") or ""), "detail": str(item.get("detail") or "")}
                for item in (result.get("thoughts") or [])
                if isinstance(item, dict)
            ],
            dict(result.get("meta") or {}),
        )

    def _derive_title(self, user_text: str) -> str:
        """从人类消息派生 ≤16 字标题（确定性截取/去问候语，不用模型）。"""

        first = next((line.strip() for line in str(user_text or "").splitlines() if line.strip()), "")
        title = re.sub(r"^[#>*\-\s\d.、)）]+", "", first)
        title = title.strip("「」『』“”\"'`（）()[]【】。.!！?？:：;；,， ")
        # 英文问候单独处理（避免 hi 误吃 history 之类）
        title = re.sub(r"^(hi|hello)\b[\s,，!！.。]*", "", title, flags=re.IGNORECASE)
        # 反复剥离：问候语 → 话语开场 → 请求前缀（最多 8 轮，不会死循环）
        for _ in range(8):
            before = title
            for prefix in _TITLE_STRIP_PREFIXES:
                if title.startswith(prefix) and len(title) > len(prefix):
                    title = title[len(prefix):].lstrip("，,、:：。.！!？? ")
                    break
            if title == before:
                break
        title = title.rstrip("吗呢吧啊～~")
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            title = "DAH 对话"
        return title[:_TITLE_MAX_CHARS].rstrip("，,、：:；;。. ")

    def _compact(self, messages: list[dict[str, str]]) -> tuple[str, dict[str, str]]:
        """从已有消息抽要点（不新增事实）。"""

        rows: list[str] = []
        for item in messages[-8:]:
            role = str(item.get("role") or "user")
            if role == "system":
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            rows.append(f"- {_ROLE_CN.get(role, role)}：{_clip(text, 120)}")
        content = "## 对话要点\n" + ("\n".join(rows) if rows else "（没有可摘要的消息）")
        content += "\n\n> 摘要只取自已有消息，未新增事实。"
        thought = {
            "title": "会话摘要",
            "detail": f"从 {len(messages)} 条已有消息抽取 {len(rows)} 条要点（不调用模型、不新增事实）",
        }
        return content, thought

    def _default(self, has_user: bool) -> tuple[str, str, list[dict[str, str]], dict[str, Any]]:
        lines = ["# DAH 确定性内核（不是通用 LLM）"]
        if not has_user:
            lines.append("\n没有收到用户消息：请在 messages 里提供 role=user 的内容。")
        lines.extend(
            [
                "\n我可以按确定性能力类别处理（每条结论都能追到真实字段）：",
                "- 失败归因：粘贴报错/Traceback，输出 Top 假设、最小诊断集、证据链、下一步探针",
                "- 规格/需求：把一句话需求变成可执行 SPEC 草稿 + 待澄清问题",
                "- 计划：生成任务 DAG（任务数/分层/依赖）",
                "- 设计：风格/调色板/字体/CSS 变量（离线设计库）",
                "- 经验：检索历史失败→修复经验与检查项",
                "- 能力：说明能交付/不能交付什么",
                "\n## 示例（可直接复制）",
                "1. `修一下：ModuleNotFoundError: No module named 'requests'`",
                "2. `做一个记账 CLI：仅标准库，支持 add/list/sum，数据存 JSON`",
                "3. `设计一套 SaaS 数据看板 深色 配色`",
                "\n## 边界",
                "- 不做开放域知识问答/闲聊/创作；这些请切回 LLM 模型。",
                "- 证据不足时会明确返回 unknown/低置信度，不编造答案。",
            ]
        )
        thoughts = [
            {
                "title": "路由判定",
                "detail": "未命中失败/规格/计划/设计/经验/能力路由；返回能力边界说明（不编造答案）",
            }
        ]
        return "default", "\n".join(lines), thoughts, {"engine": "dah.gateway"}

    # ---------------------------------------------------------------- 收尾
    def _finalize(self, content: Any) -> str:
        text = str(content or "").strip()
        if len(text) <= self.max_chars:
            return text
        marker = f"\n\n…（已按 {self.max_chars} 字截断）"
        return text[: max(0, self.max_chars - len(marker))] + marker


def describe_routes() -> str:
    """路由表的中文速览（供 CLI/MCP/文档复用）。"""

    return " → ".join(ROUTE_TABLE)
