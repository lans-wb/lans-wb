"""知识型问答路由：本地 RAG（slm sidecar）+ 可选联网检索 → 带出处的证据式回答。

OWNED BY: lead（v0.4.1 修复/增强）。设计原则：

- **不调用任何 LLM**：答案由检索结果「编号 + 原文摘录」组装，未做语义改写；
- **本地优先**：先走本地 RAG（slm sidecar，T0/T1/T2 正式库，不联网）；
- **相关性硬校验**：真实踩坑——问「确定性有限自动机」时本地 RAG 返回了「大项目审计报告」
  且 rerank 分数 1.0。这里用**确定性关键词覆盖**再过滤一遍（中文 2-gram + 英文词元），
  覆盖不足的证据直接丢弃，宁可说「没有依据」也不把无关文档当证据；
- **联网兜底**：本地无相关证据且允许联网时，走本地 SearXNG（`dah.bridge.web.web_search`），
  结果标注 T3 未跨源验证；不抓正文（避免慢与隐私面），只给标题/URL/摘要；
- **不阻塞**：sidecar 首次启动/异常时用带超时的 daemon 线程调用（默认 12s），
  失败后进入冷却期（90s），后续请求直接降级，不把 gateway 拖死；
- **诚实边界**：全都没有依据时明确写「没查到可靠依据」+ 可执行下一步，不编造。
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable

__all__ = [
    "MAX_CONTENT_CHARS",
    "answer",
    "is_knowledge_question",
    "extract_terms",
    "relevance_hits",
    "relevance_metrics",
]

#: 正文最大字符（router 还会再按自身上限收口）。
MAX_CONTENT_CHARS = 4000
#: 单次 RAG / 联网调用超时（秒）。
RAG_TIMEOUT_S = 12.0
WEB_TIMEOUT_S = 15.0
#: sidecar 失败后的冷却时间（秒）：期间不再尝试，直接降级。
UNAVAILABLE_COOLDOWN_S = 90.0
#: 本地证据最多展示条数。
LOCAL_MAX_ITEMS = 3
#: 联网线索最多展示条数。
WEB_MAX_ITEMS = 4
#: 单条摘录最大字符。
_EXCERPT_CHARS = 420

#: 判定「知识型问题」的中文标记（确定性字符串匹配，不做语义猜测）。
_QUESTION_MARKERS: tuple[str, ...] = (
    "是什么",
    "什么是",
    "为什么",
    "怎么",
    "如何",
    "哪个",
    "哪些",
    "多少",
    "是否",
    "请问",
    "介绍",
    "解释",
    "区别",
    "定义",
    "原理",
    "背景",
    "历史",
    "谁",
    "哪年",
    "什么时候",
    "有什么",
)
#: 明显是「动手任务」而非「知识问答」的动词前缀：不交给知识路由。
_ACTION_MARKERS: tuple[str, ...] = (
    "帮我写",
    "写个",
    "写一个",
    "写一段",
    "生成",
    "实现",
    "开发",
    "做一个",
    "做个",
    "修一下",
    "改一下",
    "重构",
    "部署",
    "运行",
    "执行",
)
#: 中文疑问/虚词（从检索词元里剔除，提高关键词覆盖判定的信噪比）。
_QUERY_STOP: tuple[str, ...] = (
    "是什么意思",
    "什么意思",
    "是什么",
    "什么是",
    "为什么",
    "怎么样",
    "怎么",
    "如何",
    "请问",
    "请",
    "帮我",
    "解释一下",
    "解释",
    "介绍一下",
    "介绍",
    "一下",
    "哪些",
    "哪个",
    "多少",
    "是否",
    "有什么",
    "什么",
    "的区别",
    "区别",
    "的定义",
    "定义",
    "原理",
    "含义",
    "背景",
    "历史",
    "吗",
    "呢",
    "吧",
    "啊",
    "的",
    "了",
    "是",
    "有",
    "我",
    "你",
    "他",
    "她",
    "它",
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+#.\-]{2,}")
#: 英文疑问/虚词（不是检索术语；避免 "what is …" 把 what 当关键词）。
_ASCII_STOP: frozenset[str] = frozenset(
    {
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "why",
        "how",
        "the",
        "and",
        "for",
        "with",
        "does",
        "did",
        "this",
        "that",
        "these",
        "those",
        "can",
        "could",
        "should",
        "would",
        "you",
        "your",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "from",
        "about",
        "tell",
        "please",
        "explain",
        "introduce",
        "describe",
        "give",
        "some",
        "any",
        "into",
        "than",
        "then",
        "there",
        "here",
        "also",
        "using",
        "use",
        "used",
        "and/or",
    }
)

#: sidecar 冷却状态（模块级；gateway 是多线程，读写用锁）。
_STATE_LOCK = threading.Lock()
_UNAVAILABLE_UNTIL: dict[str, float] = {"rag": 0.0, "web": 0.0}


# ---------------------------------------------------------------------------
# 问题识别 / 检索词元
# ---------------------------------------------------------------------------
def is_knowledge_question(text: str) -> bool:
    """判断是否值得走「知识检索」路由（确定性规则，不猜语义）。"""

    value = str(text or "").strip()
    if not (4 <= len(value) <= 600):
        return False
    if any(marker in value for marker in _ACTION_MARKERS):
        return False
    if "?" in value or "？" in value:
        return True
    return any(marker in value for marker in _QUESTION_MARKERS)


def _strip_query_stops(run: str) -> str:
    """把疑问词/虚词从一段连续中文里剔除（替换成空格，避免拼接出新词）。"""

    value = str(run or "")
    for stop in _QUERY_STOP:
        if stop and stop in value:
            value = value.replace(stop, " ")
    return value


def extract_terms(text: str) -> list[str]:
    """抽取确定性检索词元：中文 2-gram + 整段短词 + 英文单词（去重、保序）。"""

    value = str(text or "")
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        term = term.strip()
        if len(term) < 2 or term in seen:
            return
        seen.add(term)
        terms.append(term)

    for run in _CJK_RE.findall(value):
        cleaned = _strip_query_stops(run)
        for segment in cleaned.split():
            if len(segment) < 2:
                continue
            if 2 <= len(segment) <= 10:
                add(segment)
            for index in range(len(segment) - 1):
                add(segment[index: index + 2])
    for token in _ASCII_RE.findall(value):
        if token.lower() in _ASCII_STOP:
            continue
        add(token)
    return terms


def relevance_hits(text: str, terms: list[str]) -> int:
    """统计一段文本覆盖了多少个检索词元（大小写不敏感）。"""

    if not text or not terms:
        return 0
    haystack = str(text).lower()
    return sum(1 for term in terms if term and term.lower() in haystack)


#: 相关性判定：中文最长公共连续子串至少这么长，才算「真的在讲同一件事」。
_MIN_MATCH_RUN = 4
#: 英文词元最小长度（DFA/GIL/Python 这类术语按词元命中即可）。
_MIN_ASCII_TERM = 3


def _compact_cjk(text: str) -> str:
    """去掉疑问词与标点，只留连续中文（用于最长公共子串判定）。"""

    value = str(text or "")
    runs = _CJK_RE.findall(value)
    return "".join(_strip_query_stops(run).replace(" ", "") for run in runs)


def _longest_common_run(needle: str, haystack: str) -> int:
    """needle 与 haystack 的最长公共连续中文子串长度（只查 needle 的 n-gram）。"""

    if not needle or not haystack:
        return 0
    limit = min(8, len(needle))
    for size in range(limit, _MIN_MATCH_RUN - 1, -1):
        for start in range(0, len(needle) - size + 1):
            if needle[start: start + size] in haystack:
                return size
    return 0


def _web_queries(question: str, terms: list[str]) -> list[str]:
    """联网查询词：原问题 + 纯英文术语组合（英文检索明显更稳，中文查询在本地 SearXNG 上质量差）。"""

    queries = [question]
    ascii_terms = sorted({term for term in terms if term.isascii() and len(term) >= _MIN_ASCII_TERM})
    if ascii_terms:
        combined = " ".join(ascii_terms)
        if combined.lower() != question.lower():
            queries.append(combined)
    return queries


def relevance_metrics(question: str, text: str, *, title: str = "") -> dict[str, Any]:
    """确定性相关性度量：中文最长匹配片段 + 英文术语覆盖（用于过滤无关证据）。

    判定规则（宁可漏召回，也不拿无关文档充数）：
    - 中文：问题与证据的最长公共连续子串 ≥ 4；
    - 英文：缩写/带数字的术语（DFA/GIL/Python3）命中 1 个即可；普通英文术语需命中
      `min(2, 术语数)` 个不同术语（问 "Python 的 GIL" 要同时命中 python 和 gil；
      只命中通用的 "python" 不算——真实踩坑：问 GIL 时把 Python.org 首页当证据）。
    """

    needle = _compact_cjk(question)
    haystack = _compact_cjk(text + " " + title)
    run = _longest_common_run(needle, haystack)
    terms = extract_terms(question)
    ascii_raw = [term for term in terms if term.isascii() and len(term) >= _MIN_ASCII_TERM]
    ascii_terms = sorted({term.lower() for term in ascii_raw})
    #: 缩写/带数字的术语（DFA/GIL/Python3）判别力强：命中一个就够。
    specific = {term.lower() for term in ascii_raw if term.isupper() or any(ch.isdigit() for ch in term)}
    combined = f"{text} {title}".lower()
    hits = [term for term in ascii_terms if term in combined]
    required = min(2, len(ascii_terms))
    ascii_ok = bool(hits) and (len(hits) >= required or any(term in hits for term in specific))
    return {
        "run": run,
        "ascii": hits,
        "title_ascii": [term for term in ascii_terms if term in title.lower()],
        "relevant": bool(run >= _MIN_MATCH_RUN or ascii_ok),
    }



# ---------------------------------------------------------------------------
# sidecar 调用（带超时 + 冷却，不抛异常）
# ---------------------------------------------------------------------------
def _call_with_timeout(fn: Callable[[], Any], timeout: float) -> dict[str, Any]:
    """daemon 线程里执行 fn；超时返回 {"timeout": True}，异常返回 {"error": ...}。"""

    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 调用结果统一归一，不向上抛
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True, name="dah-gateway-knowledge")
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return {"timeout": True}
    if "error" in box:
        exc = box["error"]
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {"value": box.get("value")}


def _cooldown(name: str) -> float:
    with _STATE_LOCK:
        return max(0.0, _UNAVAILABLE_UNTIL.get(name, 0.0) - time.time())


def _mark_unavailable(name: str) -> None:
    with _STATE_LOCK:
        _UNAVAILABLE_UNTIL[name] = time.time() + UNAVAILABLE_COOLDOWN_S


def _clear_unavailable(name: str) -> None:
    with _STATE_LOCK:
        _UNAVAILABLE_UNTIL[name] = 0.0


def _local_rag(question: str) -> dict[str, Any]:
    """本地 RAG：返回 {ok, evidence:[...], error}（不抛异常）。

    用 `rag_search`（混合检索，热调用 ~0.3–0.6s）而不是 `rag_agent`（rerank 3s+）：
    gateway 是同步响应，延迟优先；证据真伪由下面的确定性相关性过滤把关。
    """

    remaining = _cooldown("rag")
    if remaining > 0:
        return {"ok": False, "evidence": [], "error": f"本地 RAG 冷却中（{remaining:.0f}s 后重试）", "cooldown": True}
    from ..bridge import slm  # 延迟导入：gateway 启动不依赖 bridge/子进程

    outcome = _call_with_timeout(lambda: slm.rag_search(question, top_k=8), RAG_TIMEOUT_S)
    if outcome.get("timeout"):
        _mark_unavailable("rag")
        return {"ok": False, "evidence": [], "error": f"本地 RAG 超时（>{RAG_TIMEOUT_S:.0f}s）"}
    if "error" in outcome:
        _mark_unavailable("rag")
        return {"ok": False, "evidence": [], "error": str(outcome["error"])}
    result = outcome.get("value")
    if not isinstance(result, dict):
        _mark_unavailable("rag")
        return {"ok": False, "evidence": [], "error": "本地 RAG 返回类型异常"}
    if not result.get("ok"):
        _mark_unavailable("rag")
        return {
            "ok": False,
            "evidence": [],
            "error": str(result.get("error") or "本地 RAG 不可用"),
            "hint": str(result.get("hint") or ""),
        }
    _clear_unavailable("rag")
    evidence = [item for item in (result.get("hits") or []) if isinstance(item, dict)]
    return {"ok": True, "evidence": evidence, "error": ""}


def _web_search(queries: list[str]) -> dict[str, Any]:
    """本地 SearXNG 搜索：返回 {ok, results:[...], error}（不抛异常）。"""

    remaining = _cooldown("web")
    if remaining > 0:
        return {"ok": False, "results": [], "error": f"联网检索冷却中（{remaining:.0f}s 后重试）", "cooldown": True}
    from ..bridge import web  # 延迟导入

    outcome = _call_with_timeout(lambda: web.web_search(queries, n=12), WEB_TIMEOUT_S)
    if outcome.get("timeout"):
        _mark_unavailable("web")
        return {"ok": False, "results": [], "error": f"联网检索超时（>{WEB_TIMEOUT_S:.0f}s）"}
    if "error" in outcome:
        _mark_unavailable("web")
        return {"ok": False, "results": [], "error": str(outcome["error"])}
    result = outcome.get("value")
    if not isinstance(result, dict):
        _mark_unavailable("web")
        return {"ok": False, "results": [], "error": "联网检索返回类型异常"}
    if not result.get("ok"):
        _mark_unavailable("web")
        return {"ok": False, "results": [], "error": str(result.get("error") or "联网检索不可用")}
    _clear_unavailable("web")
    results = [item for item in (result.get("results") or []) if isinstance(item, dict)]
    return {"ok": True, "results": results, "error": ""}


# ---------------------------------------------------------------------------
# 证据选择 / 组装
# ---------------------------------------------------------------------------
def _clip(text: Any, limit: int = _EXCERPT_CHARS) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _excerpt(text: Any, question: str, *, limit: int = _EXCERPT_CHARS) -> str:
    """截取命中位置附近的一段原文（比固定取开头更容易看到关键句）。"""

    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    terms = sorted(
        (term for term in extract_terms(question) if not term.isascii() and len(term) >= 3),
        key=len,
        reverse=True,
    )
    for term in terms:
        position = value.find(term)
        if position < 0:
            continue
        start = max(0, position - 60)
        window = value[start: start + limit]
        prefix = "…" if start > 0 else ""
        suffix = "…" if start + limit < len(value) else ""
        return f"{prefix}{window}{suffix}"
    return value[: max(0, limit - 1)] + "…"


def _select_local(evidence: list[dict[str, Any]], question: str) -> list[dict[str, Any]]:
    """按确定性相关性过滤本地证据（中文最长匹配 ≥4 或英文术语命中）。"""

    scored: list[tuple[int, int, float, dict[str, Any]]] = []
    for item in evidence:
        haystack = " ".join(
            str(item.get(key) or "")
            for key in ("section", "text", "snippet", "source")
        )
        metrics = relevance_metrics(question, haystack, title=str(item.get("title") or ""))
        if not metrics["relevant"]:
            continue
        try:
            rank = float(item.get("rerank_score") or item.get("score") or 0.0)
        except (TypeError, ValueError):
            rank = 0.0
        scored.append((int(metrics["run"]), len(metrics["ascii"]), rank, item))
    scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    return [item for _run, _ascii, _rank, item in scored[:LOCAL_MAX_ITEMS]]


def _select_web(results: list[dict[str, Any]], question: str) -> list[dict[str, Any]]:
    """联网结果按同一套确定性相关性过滤；相关度高的先出，同域名最多 2 条。"""

    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for item in results:
        title = str(item.get("title") or "")
        snippet = str(item.get("snippet") or "")
        metrics = relevance_metrics(question, snippet, title=title)
        if not metrics["relevant"]:
            continue
        candidates.append((len(metrics["ascii"]), int(metrics["run"]), item))
    # 命中的英文术语越多越相关（GIL+Python 的文章排在「GIL 输电线路」前面）
    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)

    picked: list[dict[str, Any]] = []
    per_domain: dict[str, int] = {}
    for ascii_count, run, item in candidates:
        domain = str(item.get("domain") or item.get("url") or "")
        if per_domain.get(domain, 0) >= 2:
            continue
        per_domain[domain] = per_domain.get(domain, 0) + 1
        picked.append({**item, "_ascii": ascii_count, "_run": run})
        if len(picked) >= WEB_MAX_ITEMS:
            break
    return picked


def _local_section(selected: list[dict[str, Any]], question: str) -> list[str]:
    lines = ["## 本地知识库证据（原文摘录，非 LLM 生成）"]
    for index, item in enumerate(selected, start=1):
        citation = str(item.get("citation_id") or item.get("id") or f"E{index}")
        trust = str(item.get("trust") or item.get("status") or "T0")
        title = str(item.get("title") or "（无标题）")
        source = str(item.get("source") or "")
        section = str(item.get("section") or "")
        lines.append(f"### [{citation}] {title}（{trust}）")
        location = " > ".join(part for part in (source, section) if part)
        if location:
            lines.append(f"- 位置：{location}")
        lines.append(f"- 摘录：{_excerpt(item.get('text') or item.get('snippet') or '', question)}")
    return lines


def _web_section(selected: list[dict[str, Any]]) -> list[str]:
    lines = ["## 联网检索线索（SearXNG 本地搜索；T3 未验证）"]
    for index, item in enumerate(selected, start=1):
        title = str(item.get("title") or item.get("url") or "（无标题）")
        url = str(item.get("url") or "")
        lines.append(f"{index}. [S{index}] {_clip(title, 160)}")
        if url:
            lines.append(f"   - 链接：{url}")
        snippet = _clip(item.get("snippet") or "", 200)
        if snippet:
            lines.append(f"   - 摘要：{snippet}")
    return lines


def _thoughts(
    *,
    question: str,
    terms: list[str],
    rag: dict[str, Any],
    selected: list[dict[str, Any]],
    web: dict[str, Any],
    web_selected: list[dict[str, Any]],
    web_queries: int,
    used_web: bool,
) -> list[dict[str, str]]:
    """真实思考步：每一步都来自本次调用的真实计数，不写套话。"""

    evidence = rag.get("evidence") or []
    steps: list[dict[str, str]] = [
        {
            "title": "问题识别",
            "detail": f"长度 {len(question)} 字，命中知识型疑问标记；按知识检索路由处理（不调用 LLM）",
        },
        {
            "title": "检索词元",
            "detail": f"确定性抽取 {len(terms)} 个词元（中文 2-gram + 英文词元），"
            f"示例：{'、'.join(terms[:6]) or '（无）'}；相关性判定用中文最长公共子串≥4 或英文术语命中",
        },
        {
            "title": "本地 RAG",
            "detail": (
                f"rag_agent 返回 evidence {len(evidence)} 条；关键词覆盖过滤后保留 {len(selected)} 条"
                if rag.get("ok")
                else f"本地 RAG 未返回证据：{rag.get('error') or '未知原因'}"
            ),
        },
    ]
    if used_web:
        steps.append(
            {
                "title": "联网兜底",
                "detail": (
                    f"web_search（{web_queries} 组查询）返回 {len(web.get('results') or [])} 条；"
                    f"关键词过滤后保留 {len(web_selected)} 条"
                    if web.get("ok")
                    else f"联网检索不可用：{web.get('error') or '未知原因'}"
                ),
            }
        )
    if selected:
        conclusion = f"采用 {len(selected)} 条本地证据（T0/T1/T2 正式库），按原文摘录组装，未做语义改写"
    elif web_selected:
        conclusion = f"本地无相关证据，采用 {len(web_selected)} 条联网线索（T3，未跨源验证）"
    else:
        conclusion = "本地与联网都没有可用依据：明确回复「没查到」，不编造"
    steps.append({"title": "结论策略", "detail": conclusion})
    return steps


def answer(question: str, *, use_web: bool = True) -> dict[str, Any]:
    """回答一个知识型问题（证据式，不调 LLM）。返回 {content, thoughts, sources, meta}。"""

    text = str(question or "").strip()
    terms = extract_terms(text)
    rag = _local_rag(text)
    selected = _select_local(rag.get("evidence") or [], text) if rag.get("ok") else []

    used_web = bool(use_web and not selected)
    web: dict[str, Any] = {"ok": False, "results": [], "error": "未启用（gateway 以 --no-web 启动）"}
    web_selected: list[dict[str, Any]] = []
    web_queries = 0
    if used_web:
        queries = _web_queries(text, terms)
        web_queries = len(queries)
        web = _web_search(queries)
        if web.get("ok"):
            web_selected = _select_web(web.get("results") or [], text)

    lines: list[str] = []
    if selected:
        lines.append("# 本地知识库依据（DAH 确定性检索，不调用 LLM）")
        lines.append(f"- 问题：{_clip(text, 200)}")
        lines.append(f"- 命中：本地 RAG {len(rag.get('evidence') or [])} 条；相关性过滤后保留 {len(selected)} 条")
        lines.extend([""] + _local_section(selected, text))
        lines.extend(
            [
                "",
                "## 说明",
                "以上为知识库原文摘录（未做语义改写），引用时以原文为准；",
                "如需确定性结论（失败归因/规格/计划），请用对应的专门路由。",
            ]
        )
    elif web_selected:
        lines.append("# 检索线索（本地知识库无相关依据 → 联网检索）")
        lines.append(f"- 问题：{_clip(text, 200)}")
        lines.append(f"- 本地 RAG：命中 {len(rag.get('evidence') or [])} 条，关键词相关性过滤后 0 条可用")
        lines.append(f"- 联网：{len(web.get('results') or [])} 条结果；关键词过滤后保留 {len(web_selected)} 条")
        lines.extend([""] + _web_section(web_selected))
        lines.extend(
            [
                "",
                "> 以上为检索线索，未做跨源一致性验证；关键结论请点开原文核对，",
                "> 或把权威资料入库（knowledge_ingest）后重新提问。",
            ]
        )
    else:
        lines.append("# 没查到可靠依据（DAH 不做无证据回答）")
        lines.append(f"- 问题：{_clip(text, 200)}")
        lines.append(
            f"- 本地知识库：{'RAG 命中 ' + str(len(rag.get('evidence') or [])) + ' 条，相关性过滤后 0 条可用' if rag.get('ok') else '不可用（' + str(rag.get('error') or '未知原因') + '）'}"
        )
        if not use_web:
            lines.append("- 联网检索：已关闭（gateway 以 --no-web 启动）")
        elif web.get("ok"):
            lines.append(
                f"- 联网检索：返回 {len(web.get('results') or [])} 条，但都没有通过关键词相关性校验"
            )
        else:
            lines.append(f"- 联网检索：不可用（{web.get('error') or '未知原因'}）")
        lines.extend(
            [
                "",
                "## 下一步（可执行）",
                "1. 换用更具体的名词/术语重新提问（或给英文名/全称）；",
                "2. 把相关资料入库：`knowledge_ingest(paths=[...])`，再问一次；",
                "3. 确定性任务走专门能力：失败归因（贴报错）、规格、任务计划、设计系统建议。",
            ]
        )

    content = "\n".join(lines).strip()
    if len(content) > MAX_CONTENT_CHARS:
        content = content[: MAX_CONTENT_CHARS - 20].rstrip() + "\n\n…（已截断）"
    sources = len(selected) + len(web_selected)
    return {
        "content": content,
        "thoughts": _thoughts(
            question=text,
            terms=terms,
            rag=rag,
            selected=selected,
            web=web,
            web_selected=web_selected,
            web_queries=web_queries,
            used_web=used_web,
        ),
        "sources": sources,
        "meta": {
            "engine": "dah.gateway.knowledge",
            "rag_ok": bool(rag.get("ok")),
            "rag_evidence": len(rag.get("evidence") or []),
            "rag_kept": len(selected),
            "web_used": used_web,
            "web_ok": bool(web.get("ok")),
            "web_results": len(web.get("results") or []),
            "web_kept": len(web_selected),
        },
    }
