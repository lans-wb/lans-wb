"""联网检索 / 抓取 / 确定性研究流水线（slm sidecar 的 web_search + web_fetch）。

关键设计：
- **不重写搜索/抓取**：全部走 MCP 工具 `web_search` / `web_fetch`；
- `web_search(queries)`：str 或 list 多查询合并、按 URL 去重、合并 found_by（sidecar 已并发检索）；
- `web_fetch(urls)`：抓正文（sidecar 单次 ≤3 个 URL），返回 citation/正文/缓存命中；
- `research(queries)` 是确定性研究流水线（无 LLM）：
      (可选 RAG) → 多查询搜索 → URL/域名去重 → 权威度启发式排序（权重显式常量）
      → 抓取 top N 正文 → 句子级事实抽取（数字/断言）→ ≥2 独立域名一致才标 agreement
      → 输出 ResearchResult（sources/findings/gaps/text）；
- 磁盘缓存：`data/bridge/cache/web/<sha256>.json` + TTL（默认 1 小时，可用
  `DAH_BRIDGE_CACHE_TTL` 覆盖）；研究结果的 cache_hits 统计子调用命中次数；
- 所有函数失败返回 ok=False + error + hint，不抛异常；sidecar 不可用明确 unavailable。

引用规则：搜索结果只是 T3 线索；关键结论必须有 ≥2 独立域名一致（agreement=True），
否则写入 gaps，禁止把单源内容当已验证事实。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import paths, util
from ..schemas import ResearchResult
from .client import UNAVAILABLE_HINT, mcp_call
from .servers import SLM_TOOL_HINTS

SERVER = "slm"

# ---------------------------------------------------------------------------
# 显式常量：权威度启发式权重（research 排序的唯一依据，便于审计/调参）
# ---------------------------------------------------------------------------
#: 已知权威域名（官方文档/标准/学术/代码托管）基础加分
AUTHORITY_WEIGHTS: dict[str, float] = {
    "docs.python.org": 10.0,
    "www.python.org": 9.0,
    "developer.mozilla.org": 10.0,
    "learn.microsoft.com": 9.0,
    "docs.microsoft.com": 9.0,
    "learn.microsoft.com": 9.0,
    "docs.github.com": 8.0,
    "github.com": 6.5,
    "stackoverflow.com": 6.0,
    "arxiv.org": 8.0,
    "w3.org": 9.0,
    "www.w3.org": 9.0,
    "rfc-editor.org": 9.0,
    "www.rfc-editor.org": 9.0,
    "ietf.org": 8.0,
    "en.wikipedia.org": 6.0,
    "zh.wikipedia.org": 6.0,
    "pypi.org": 8.0,
    "nodejs.org": 8.5,
    "go.dev": 8.5,
    "rust-lang.org": 8.5,
    "modelcontextprotocol.io": 10.0,
    "modelcontextprotocol.github.io": 9.0,
    "docs.anthropic.com": 9.5,
    "anthropic.com": 7.0,
    "platform.openai.com": 9.5,
    "openai.com": 7.0,
    "docs.rs": 8.0,
    "pkg.go.dev": 8.0,
}
#: 顶级域加分（.gov/.edu 更可信）
AUTHORITY_TLD_WEIGHTS: dict[str, float] = {"gov": 8.0, "edu": 7.0, "mil": 6.0, "org": 2.0}
#: 官方子域名前缀加分（docs./developer./learn./api./support.）
AUTHORITY_SUBDOMAIN_PREFIXES: tuple[str, ...] = (
    "docs.",
    "developer.",
    "developers.",
    "learn.",
    "api.",
    "support.",
    "help.",
)
AUTHORITY_SUBDOMAIN_BONUS = 4.0
#: 被多个关键词命中（found_by 越多越可能是核心来源）
AUTHORITY_MULTI_QUERY_BONUS = 1.5
AUTHORITY_MULTI_QUERY_MAX = 3
#: 搜索结果原始排序位次加成（越靠前越相关）
AUTHORITY_POSITION_BONUS = 0.5
AUTHORITY_POSITION_MAX = 4
#: 默认基础分（未知域名）
AUTHORITY_DEFAULT = 3.0
#: 每个域名在抓取候选里最多保留的条数（避免同一站点垄断）
AUTHORITY_DOMAIN_CAP = 2

#: 检索缓存 TTL（秒）
CACHE_TTL_SECONDS = 3600
#: 单次 web_search 最多提交的查询数（sidecar 并发检索）
MAX_QUERIES = 6
#: sidecar web_fetch 单次上限（与 sidecar max_urls_per_call 对齐）
MAX_FETCH_URLS = 3
#: research 默认抓取来源数
DEFAULT_FETCH_TOP = 2
#: 事实抽取上限
MAX_FACTS = 40
#: 本地 RAG 证据的**相关性门槛**：查询词元（英文词 + 中文 2-gram）在证据里命中的比例
#: 与命中个数都要达标，否则丢弃。只看比例会被单个常见词放过去（「Python GIL」里的
#: "python" 一词就能让无关文档达到门槛），所以必须同时要求命中 ≥2 个不同单元。
#: 实测（第 58 轮）：3 篇无关文档 overlap=0.00/hits=0，相关文档 0.50/hits=2，
#: 所以 0.2 + 2 能稳稳分开。目的只是滤掉"完全无关"的本地文档，不是精细排序。
RAG_MIN_OVERLAP = 0.2
RAG_MIN_HITS = 2
#: 检索结果对问题关键词的最低覆盖度：低于此值就写进 gaps 提示"可能只匹配了部分关键词"。
#: 实测（第 59 轮）：`phase vocoder phasiness reduction` 修前只命中 phase 一个词
#: （覆盖度 ~0.25），修后（自动拆 2 词窗口）能命中文档里的 vocoder 等专业词。
KEYWORD_COVERAGE_MIN = 0.5
#: 文本一致性判定的字符 4-gram 相似度阈值
TEXT_AGREEMENT_THRESHOLD = 0.62
#: 句子级事实：最小/最大长度
MIN_FACT_CHARS = 12
MAX_FACT_CHARS = 240
#: 断言类句子提示词（中文/英文）
ASSERTION_HINTS: tuple[str, ...] = (
    "是",
    "为",
    "表示",
    "表明",
    "显示",
    "支持",
    "提供",
    "需要",
    "必须",
    "可以",
    "通过",
    "达到",
    "包括",
    "属于",
    "说明",
    "is ",
    "are ",
    "means",
    "support",
    "require",
    "provide",
)
#: 数字/百分比正则
_NUMBER_RE = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?%?")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*|\n+")
_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _domain(url: str) -> str:
    """URL -> 小写域名（去掉端口/认证；失败返回空串）。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().strip(".")
    return host


def _normalize_queries(queries: Any) -> list[str]:
    """str/list/tuple -> 去空去重的查询列表（保持顺序，最多 MAX_QUERIES 个）。"""
    if queries is None:
        items: list[Any] = []
    elif isinstance(queries, str):
        items = [queries]
    elif isinstance(queries, (list, tuple, set)):
        items = list(queries)
    else:
        items = [queries]
    normalized: list[str] = []
    for item in items:
        text = " ".join(str(item or "").split())
        if text and text not in normalized:
            normalized.append(text)
    return normalized[:MAX_QUERIES]


def _keyword_coverage(query: str, results: list[dict[str, Any]]) -> float | None:
    """检索结果对查询关键词的覆盖度（0~1，无可用关键词时返回 None）。

    只统计**有信息量**的词（长度 ≥4 的英文词 / 中文 2-gram），不看虚词。
    用途是发现"上游只匹配了第一个词"的跑偏：`phase vocoder phasiness reduction`
    只返回「phase 是什么意思」词典页时，vocoder/phasiness/reduction 全无命中 → 覆盖度低。
    """
    units = _query_units(query)
    informative = {unit for unit in units if len(unit) >= 4 or re.search(r"[\u4e00-\u9fa5]", unit)}
    if not informative:
        return None
    haystack = " ".join(
        str(item.get("title") or "") + " " + str(item.get("snippet") or "")
        for item in results[:12]
    ).lower()
    hit = 0
    for unit in informative:
        if unit in haystack:
            hit += 1
    return hit / len(informative)


def _split_long_query(query: str) -> list[str]:
    """把长查询拆成 2 词窗口的子查询（用于绕过上游"只匹配第一个词"的退火）。

    实测（第 59 轮，SearXNG→Bing 中国索引）：

    | 查询 | 含专业词的结果 |
    |---|---|
    | `phase vocoder phasiness reduction` | **0/8**（全是「PHASE 中文翻译」「phase 是什么意思」） |
    | `"phase vocoder phasiness reduction"`（加引号） | **0/8**（引号无效） |
    | `phase vocoder` | **4/8**（Wikipedia「Phase vocoder」、HAL 论文） |
    | `phasiness reduction vocoder` | 4 条「2027年节假日怎么放假」（完全无关） |

    也就是说：**词越多越糟，2 词反而有效**。所以长查询要拆成 2 词窗口并行搜，
    再合并去重 —— 这是 DAH 侧能做、且不改上游的做法。

    返回**不含原查询**的补充子查询（原查询仍会单独发一次）。
    """
    words = str(query or "").split()
    if len(words) < 3:
        return []
    pair_style = " ".join(words) == str(query or "").strip()  # 纯空格分隔（中文不分词时拆不动）
    if not pair_style:
        return []
    windows: list[str] = []
    for start in range(len(words) - 1):
        window = " ".join(words[start:start + 2])
        # 只保留"看起来有信息量"的窗口：至少一个词长度 >= 4（避免 the of 这种）
        if any(len(word) >= 4 for word in words[start:start + 2]):
            windows.append(window)
    # 最多补 MAX_QUERIES-1 个，且窗数超过上限时优先保留**靠后**的窗口
    # （前面的词通常更通用、更容易命中词典页，靠后的更专指）
    limit = max(0, MAX_QUERIES - 1)
    if len(windows) > limit:
        windows = windows[len(windows) - limit:]
    return windows


def _expand_queries(queries: Any) -> list[str]:
    """归一化 + 长查询自动拆分成 2 词窗口（总条数不超过 MAX_QUERIES）。"""
    normalized = _normalize_queries(queries)
    expanded: list[str] = []
    for query in normalized:
        if query not in expanded:
            expanded.append(query)
    for query in normalized:
        for window in _split_long_query(query):
            if window not in expanded:
                expanded.append(window)
            if len(expanded) >= MAX_QUERIES:
                return expanded[:MAX_QUERIES]
    return expanded[:MAX_QUERIES]


def _client_call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """调用 slm 工具并归一化（不抛异常）。"""
    try:
        raw = mcp_call(SERVER, tool, **arguments)
    except Exception as exc:  # noqa: BLE001 - 封装层不抛异常
        return {
            "ok": False,
            "server": SERVER,
            "tool": tool,
            "text": "",
            "data": {},
            "error": f"{type(exc).__name__}: {exc}",
            "hint": SLM_TOOL_HINTS.get(tool, "检查 server_status"),
            "duration_ms": 0,
            "unavailable": False,
        }
    if not isinstance(raw, dict):
        raw = {"ok": False, "error": f"非预期返回类型: {type(raw).__name__}"}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    ok = bool(raw.get("ok"))
    error = str(raw.get("error") or "")
    unavailable = bool(raw.get("unavailable")) or error.startswith("unavailable")
    hint = str(raw.get("hint") or "")
    if not ok and not hint:
        hint = UNAVAILABLE_HINT if unavailable else SLM_TOOL_HINTS.get(tool, "检查 server_status 后重试")
    return {
        "ok": ok,
        "server": SERVER,
        "tool": tool,
        "text": str(raw.get("text") or ""),
        "data": data,
        "error": error,
        "hint": hint,
        "duration_ms": int(raw.get("duration_ms") or 0),
        "unavailable": unavailable,
    }


# ---------------------------------------------------------------------------
# 磁盘缓存
# ---------------------------------------------------------------------------
def _cache_dir() -> Path:
    """联网结果缓存目录（可用 monkeypatch 覆盖到临时目录）。"""
    directory = paths.BRIDGE_DIR / "cache" / "web"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cache_ttl() -> int:
    raw = str(__import__("os").environ.get("DAH_BRIDGE_CACHE_TTL", "") or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = CACHE_TTL_SECONDS
    return max(0, value)


def _cache_key(tool: str, arguments: dict[str, Any]) -> str:
    payload = json.dumps({"tool": tool, "arguments": arguments}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _cache_read(key: str, *, ttl: int | None = None) -> dict[str, Any] | None:
    """读缓存；过期/损坏返回 None。"""
    path = _cache_dir() / f"{key}.json"
    payload = util.read_json(path, None)
    if not isinstance(payload, dict):
        return None
    try:
        created = float(payload.get("ts") or 0)
    except (TypeError, ValueError):
        return None
    max_age = _cache_ttl() if ttl is None else max(0, int(ttl))
    if max_age and (time.time() - created) > max_age:
        return None
    cached = payload.get("payload")
    return cached if isinstance(cached, dict) else None


def _cache_write(key: str, payload: dict[str, Any]) -> None:
    """写缓存（失败静默：缓存不是正确性依赖）。"""
    try:
        util.write_json(_cache_dir() / f"{key}.json", {"ts": time.time(), "payload": payload})
    except (OSError, ValueError):
        return


def _cached_client_call(tool: str, arguments: dict[str, Any], *, use_cache: bool = True) -> tuple[dict[str, Any], bool]:
    """带缓存的工具调用：返回 (归一化结果, 是否命中缓存)。"""
    key = _cache_key(tool, arguments)
    if use_cache:
        cached = _cache_read(key)
        if cached is not None:
            cached = dict(cached)
            cached["_cache_hit"] = True
            return cached, True
    result = _client_call(tool, arguments)
    if result.get("ok") and isinstance(result.get("data"), dict):
        _cache_write(key, result)
    return result, False


# ---------------------------------------------------------------------------
# web_search / web_fetch
# ---------------------------------------------------------------------------
def web_search(queries: Any, *, n: int = 16, use_cache: bool = True) -> dict[str, Any]:
    """多查询网页搜索（合并去重）：返回 results（含 url/domain/title/snippet/found_by）。

    长查询（≥3 词）会自动拆成 2 词窗口一起搜 —— 上游对多词查询只匹配第一个词
    （`phase vocoder phasiness reduction` 返回的全是「phase 是什么意思」词典页），
    而 2 词查询能拿到真正的专业结果（见 `_split_long_query` 的实测表）。
    """
    normalized = _expand_queries(queries)
    if not normalized:
        return {
            "ok": False,
            "server": SERVER,
            "tool": "web_search",
            "text": "",
            "data": {},
            "results": [],
            "queries": [],
            "count": 0,
            "domains": [],
            "error": "queries 不能为空",
            "hint": "把问题拆成 2~4 组不同角度关键词再检索（定义/原理/对比/实践）",
            "elapsed_ms": 0,
            "cache_hit": False,
        }
    arguments: dict[str, Any] = {"queries": normalized, "n": max(4, min(50, int(n)))}
    started = time.perf_counter()
    raw, cache_hit = _cached_client_call("web_search", arguments, use_cache=use_cache) if use_cache else (
        _client_call("web_search", arguments),
        False,
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    rows = data.get("results") if isinstance(data.get("results"), list) else []
    results: list[dict[str, Any]] = []
    seen_url: set[str] = set()
    for index, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen_url:
            continue
        seen_url.add(url)
        domain = _domain(url)
        found_by = item.get("found_by")
        if not isinstance(found_by, list):
            found_by = [str(item.get("query") or "")] if item.get("query") else []
        found_by = [str(temp) for temp in found_by if str(temp).strip()]
        results.append(
            {
                "position": len(results),
                "url": url,
                "domain": domain,
                "title": str(item.get("title") or "").strip(),
                "snippet": str(item.get("snippet") or item.get("content") or "").strip()[:600],
                "found_by": found_by,
                "provider": str(item.get("provider") or item.get("engine") or ""),
            }
        )
    domains = sorted({item["domain"] for item in results if item["domain"]})
    ok = bool(raw.get("ok"))
    return {
        "ok": ok,
        "server": SERVER,
        "tool": "web_search",
        "text": str(raw.get("text") or ""),
        "data": data,
        "results": results,
        "queries": normalized,
        "count": len(results),
        "domains": domains,
        "domain_count": len(domains),
        "error": str(raw.get("error") or ""),
        "hint": str(raw.get("hint") or "") if not ok else "",
        "elapsed_ms": elapsed_ms,
        "cache_hit": bool(cache_hit),
        "degraded": bool(data.get("degraded")),
    }


def web_fetch(urls: Any, *, max_chars: int = 6000, use_cache: bool = True) -> dict[str, Any]:
    """抓取 URL 正文（sidecar 单次 ≤3 个）：返回 pages（url/title/text/chars/ok）。"""
    if isinstance(urls, str):
        url_list = [urls]
    elif isinstance(urls, (list, tuple, set)):
        url_list = [str(item) for item in urls]
    else:
        url_list = [str(urls)] if urls else []
    url_list = [url.strip() for url in url_list if str(url).strip()]
    if not url_list:
        return {
            "ok": False,
            "server": SERVER,
            "tool": "web_fetch",
            "text": "",
            "data": {},
            "pages": [],
            "urls": [],
            "count": 0,
            "error": "urls 不能为空",
            "hint": "先 web_search 拿到 URL，再抓 2~3 条最相关来源正文",
            "elapsed_ms": 0,
            "cache_hit": False,
        }
    truncated = len(url_list) > MAX_FETCH_URLS
    targets = url_list[:MAX_FETCH_URLS]
    arguments: dict[str, Any] = {"urls": targets, "max_chars": max(300, int(max_chars))}
    started = time.perf_counter()
    raw, cache_hit = _cached_client_call("web_fetch", arguments, use_cache=use_cache) if use_cache else (
        _client_call("web_fetch", arguments),
        False,
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    rows = data.get("pages") if isinstance(data.get("pages"), list) else []
    pages: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        page_ok = bool(item.get("ok", True))
        pages.append(
            {
                "citation": str(item.get("citation") or ""),
                "url": url,
                "domain": _domain(url),
                "title": str(item.get("title") or "").strip(),
                "text": str(item.get("text") or ""),
                "snippet": str(item.get("snippet") or ""),
                "chars": int(item.get("chars") or len(str(item.get("text") or ""))),
                "ok": page_ok,
                "error": str(item.get("error") or ""),
                "truncated": bool(item.get("truncated")),
                "trust": str(item.get("trust") or "T3"),
            }
        )
    ok = bool(raw.get("ok")) and any(page["ok"] for page in pages)
    hint = str(raw.get("hint") or "") if not ok else ""
    if not pages:
        hint = hint or SLM_TOOL_HINTS["web_fetch"]
    return {
        "ok": ok,
        "server": SERVER,
        "tool": "web_fetch",
        "text": str(raw.get("text") or ""),
        "data": data,
        "pages": pages,
        "urls": targets,
        "count": len([page for page in pages if page["ok"]]),
        "error": str(raw.get("error") or ""),
        "hint": hint,
        "elapsed_ms": elapsed_ms,
        "cache_hit": bool(cache_hit),
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# 权威度排序
# ---------------------------------------------------------------------------
def authority_score(
    url: str,
    *,
    found_by: list[str] | None = None,
    position: int = 0,
) -> float:
    """权威度启发式打分（显式常量，确定性；同输入同分）。"""
    domain = _domain(url)
    score = AUTHORITY_DEFAULT
    if not domain:
        return 0.0
    # 已知权威域名（精确或子域）
    for known, weight in AUTHORITY_WEIGHTS.items():
        if domain == known or domain.endswith("." + known):
            score += weight
            break
    # 官方子域名前缀
    if domain.startswith(AUTHORITY_SUBDOMAIN_PREFIXES):
        score += AUTHORITY_SUBDOMAIN_BONUS
    # 顶级域
    tld = domain.rsplit(".", 1)[-1]
    score += AUTHORITY_TLD_WEIGHTS.get(tld, 0.0)
    # 多关键词命中（说明是核心来源）
    hits = len({str(item) for item in (found_by or []) if str(item).strip()})
    score += min(max(0, hits - 1), AUTHORITY_MULTI_QUERY_MAX) * AUTHORITY_MULTI_QUERY_BONUS
    # 搜索原始位次（越靠前越相关）
    score += max(0, min(AUTHORITY_POSITION_MAX - position, AUTHORITY_POSITION_MAX)) * AUTHORITY_POSITION_BONUS
    return round(score, 3)


#: 中文虚词/疑问词 2-gram：不能当检索内容词用（「Python GIL **是什么**」里的
#: 「是什」「什么」会让任何含"是什么"的中文文档都过相关性门槛，实测把 docmap.py /
#: C-tools-ux.md 这类无关文件放了进来）。英文停用词同理。
_QUERY_STOP_UNITS = {
    "是什", "什么", "怎么", "如何", "为什", "哪些", "哪个", "这个", "那个",
    "可以", "能不", "不能", "是否", "以及", "还有", "一个", "我们", "你们",
    "他们", "现在", "已经", "因为", "所以", "但是", "如果", "就是", "这些",
    "那些", "怎样", "多少", "请问", "简单", "一下", "介绍", "解释",
}
_QUERY_STOP_WORDS = {
    "the", "and", "for", "are", "but", "not", "you", "all", "can", "her", "was",
    "one", "our", "out", "his", "has", "how", "its", "who", "did", "yes", "what",
    "when", "where", "which", "with", "this", "that", "from", "have", "does", "is",
    "of", "to", "in", "it", "on", "be", "as", "at", "an", "or", "by", "do",
}


def _query_units(text: str) -> set[str]:
    """把查询/文档切成可比对的检索单元：英文词 + 中文 2-gram（去虚词）。

    为什么需要：本地 RAG 的 `rag_agent` 只要语料库里有东西就会返回若干条证据，
    **哪怕与问题毫不相干**。原来这些证据被无条件全收（`evidence[:8]`）且排在最前
    （因为 trust=T0 > 网页 T3），于是问「Python GIL 是什么」时排第 1~4 的是
    `docmap.py`、`C-tools-ux.md` 这种完全无关的本地文件（第 58 轮实测）。

    去虚词很重要：这类无关文档里常出现「是什么」「可以」「一个」等中文高频词，
    不滤掉的话光靠这些虚词就能凑够命中个数。
    """
    raw = str(text or "").lower()
    units: set[str] = set()
    for word in re.findall(r"[a-z0-9_]{2,}", raw):
        if word not in _QUERY_STOP_WORDS:
            units.add(word)
    # 中文：连续中文片段取 2-gram（不做分词，确定性且零依赖），滤掉虚词
    for chunk in re.findall(r"[\u4e00-\u9fa5]{2,}", raw):
        for index in range(len(chunk) - 1):
            gram = chunk[index:index + 2]
            if gram not in _QUERY_STOP_UNITS:
                units.add(gram)
    return units


def _relevance_overlap(query: str, doc: str) -> float:
    """查询单元在文档里命中的比例（0~1）。"""
    query_units = _query_units(query)
    if not query_units:
        return 0.0
    doc_units = _query_units(doc)
    if not doc_units:
        return 0.0
    return len(query_units & doc_units) / len(query_units)


def _is_relevant(query: str, doc: str, *, min_overlap: float, min_hits: int) -> bool:
    """相关性门槛：**命中比例**与**命中个数**都要够。

    只看比例会被单个常见词放过去：查询「Python GIL 是什么」切出
    {python, gi, il, 是什, 什么}，一篇无关的工具讨论文档只要提到 "python" 就得到
    1/5 = 0.2 > 0.15 的门槛（第 58 轮实测：C-tools-ux.md / docmap.py 仍排第一）。
    所以再加一条「至少命中 min_hits 个不同单元」。
    """
    query_units = _query_units(query)
    if not query_units:
        return False
    doc_units = _query_units(doc)
    hits = len(query_units & doc_units)
    return hits >= min_hits and (hits / len(query_units)) >= min_overlap


def rank_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """对搜索去重结果打权威度分并排序（每个域名最多 AUTHORITY_DOMAIN_CAP 条）。"""
    scored: list[dict[str, Any]] = []
    for item in results or []:
        row = dict(item)
        row["authority"] = authority_score(
            str(row.get("url") or ""),
            found_by=row.get("found_by") or [],
            position=int(row.get("position") or 0),
        )
        scored.append(row)
    scored.sort(key=lambda row: (-float(row["authority"]), int(row.get("position") or 0), str(row.get("url") or "")))
    capped: list[dict[str, Any]] = []
    per_domain: dict[str, int] = {}
    for row in scored:
        domain = str(row.get("domain") or "")
        if domain and per_domain.get(domain, 0) >= AUTHORITY_DOMAIN_CAP:
            continue
        per_domain[domain] = per_domain.get(domain, 0) + 1
        capped.append(row)
    return capped


# ---------------------------------------------------------------------------
# 句子级事实抽取 / 跨源一致
# ---------------------------------------------------------------------------
def _split_sentences(text: str) -> list[str]:
    """按中英文句读/换行切句（确定性）。"""
    parts = _SENTENCE_SPLIT_RE.split(str(text or ""))
    sentences: list[str] = []
    for part in parts:
        cleaned = _WS_RE.sub(" ", part).strip()
        if cleaned:
            sentences.append(cleaned)
    return sentences


def _numbers_in(text: str) -> list[str]:
    """提取数字（含百分比/小数），去重保持首次出现顺序。"""
    seen: list[str] = []
    for match in _NUMBER_RE.finditer(str(text or "")):
        token = match.group(0).strip()
        if token and token not in seen:
            seen.append(token)
    return seen


def _has_assertion(text: str) -> bool:
    lowered = text.lower()
    return any(hint.lower().strip() in lowered for hint in ASSERTION_HINTS)


def extract_facts(sources: list[dict[str, Any]], *, max_facts: int = MAX_FACTS) -> list[dict[str, Any]]:
    """从抓取正文抽句子级事实（含数字/断言），返回带来源 URL/域名的 facts。"""
    facts: list[dict[str, Any]] = []
    seen_text: set[tuple[str, str]] = set()
    for source in sources or []:
        text = str(source.get("text") or "")
        if not text:
            continue
        url = str(source.get("url") or "")
        domain = str(source.get("domain") or _domain(url))
        citation = str(source.get("citation") or "")
        for sentence in _split_sentences(text):
            if not (MIN_FACT_CHARS <= len(sentence) <= MAX_FACT_CHARS):
                continue
            numbers = _numbers_in(sentence)
            if not numbers and not _has_assertion(sentence):
                continue
            normalized = _WS_RE.sub("", sentence).lower()
            dedupe_key = (normalized, url)
            if dedupe_key in seen_text:
                continue
            seen_text.add(dedupe_key)
            facts.append(
                {
                    "text": sentence,
                    "kind": "number" if numbers else "assertion",
                    "numbers": numbers,
                    "url": url,
                    "domain": domain,
                    "citation": citation,
                }
            )
            if len(facts) >= max_facts:
                return facts
    return facts


def _normalized_ngrams(text: str, size: int = 4) -> set[str]:
    cleaned = _WS_RE.sub("", str(text or "")).lower()
    if len(cleaned) < size:
        return {cleaned} if cleaned else set()
    return {cleaned[index : index + size] for index in range(len(cleaned) - size + 1)}


def _text_similarity(left: str, right: str) -> float:
    """字符 4-gram 相似度（Jaccard 变体：交集 / 较小集合，确定性）。"""
    a = _normalized_ngrams(left)
    b = _normalized_ngrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def cross_source_agreement(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """标注跨源一致：至少 2 个独立域名满足「数字集合一致」或「文本高度相似」。"""
    enriched = [dict(fact, agreement=False, agreed_domains=[], agreed_citations=[]) for fact in facts or []]
    total = len(enriched)
    for index in range(total):
        left = enriched[index]
        agreeing_domains = {str(left.get("domain") or "")}
        agreeing_citations = [str(left.get("citation") or "")]
        for other_index in range(index + 1, total):
            right = enriched[other_index]
            left_domain = str(left.get("domain") or "")
            right_domain = str(right.get("domain") or "")
            if not left_domain or not right_domain or left_domain == right_domain:
                continue
            same_numbers = bool(left.get("numbers")) and list(left.get("numbers")) == list(right.get("numbers"))
            similar_text = _text_similarity(str(left.get("text") or ""), str(right.get("text") or "")) >= TEXT_AGREEMENT_THRESHOLD
            if same_numbers or similar_text:
                agreeing_domains.add(right_domain)
                agreeing_citations.append(str(right.get("citation") or ""))
                right["agreement"] = True
                right["agreed_domains"] = list(dict.fromkeys([*right.get("agreed_domains", []), left_domain]))
                right["agreed_citations"] = list(
                    dict.fromkeys([*right.get("agreed_citations", []), str(left.get("citation") or "")])
                )
        if len(agreeing_domains) >= 2:
            left["agreement"] = True
            left["agreed_domains"] = sorted(agreeing_domains)
            left["agreed_citations"] = list(dict.fromkeys(item for item in agreeing_citations if item))
    return enriched


# ---------------------------------------------------------------------------
# 研究流水线
# ---------------------------------------------------------------------------
def research(
    queries: Any,
    *,
    use_rag: bool = False,
    fetch_top: int = DEFAULT_FETCH_TOP,
    budget_chars: int = 6000,
    use_cache: bool = True,
) -> ResearchResult:
    """确定性研究流水线：多查询搜索 → 权威度排序 → 抓正文 → 抽事实 → 跨源一致 → gaps。

    返回 `schemas.ResearchResult`（失败也返回对象：ok=False + error，gaps 附可执行提示）。
    """
    started = time.perf_counter()
    question = _normalize_queries(queries)
    primary = question[0] if question else ""
    result = ResearchResult(
        question=primary,
        queries=question,
        sources=[],
        findings=[],
        gaps=[],
        used_rag=False,
        cache_hits=0,
        ok=True,
        error="",
        elapsed_ms=0,
        text="",
    )
    if not question:
        result.ok = False
        result.error = "queries 不能为空"
        result.gaps = ["请提供 2~4 组不同角度的关键词（定义/原理/对比/实践）"]
        result.elapsed_ms = int((time.perf_counter() - started) * 1000)
        result.text = _render_text(result)
        return result

    sources: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []
    gaps: list[str] = []
    cache_hits = 0

    # 1) 可选本地 RAG（T0/T1 证据，不联网）
    if use_rag:
        result.used_rag = True
        rag = _client_call("rag_agent", {"question": primary, "mode": "all", "budget_chars": min(2000, budget_chars)})
        if not rag.get("ok"):
            gaps.append(
                "本地 RAG 未返回证据（"
                + (rag.get("error") or "unavailable")
                + "）：可尝试 rag_status/knowledge_ingest 补充语料"
            )
        else:
            evidence = (rag.get("data") or {}).get("evidence")
            if isinstance(evidence, list) and evidence:
                # 本地证据必须**与问题相关**才收：此前无条件全收（evidence[:8]）会让
                # 语料库里任何东西都排到最前（T0 > 网页 T3），问「Python GIL」时前四条是
                # docmap.py / C-tools-ux.md 这类无关文件（第 58 轮实测）。
                kept = 0
                dropped = 0
                for index, item in enumerate(evidence[:8], start=1):
                    if not isinstance(item, dict):
                        continue
                    text = str(item.get("text") or item.get("snippet") or item.get("content") or "").strip()
                    title = str(item.get("title") or "")
                    if not _is_relevant(primary, title + "\n" + text,
                                        min_overlap=RAG_MIN_OVERLAP, min_hits=RAG_MIN_HITS):
                        dropped += 1
                        continue
                    kept += 1
                    sources.append(
                        {
                            "citation": str(item.get("citation") or f"R{index}"),
                            "source": "rag",
                            "url": str(item.get("source") or item.get("url") or ""),
                            "domain": "local-rag",
                            "title": title or "本地知识库证据",
                            "text": text,
                            "chars": len(text),
                            "authority": 0.0,
                            "trust": str(item.get("trust") or "T0/T1"),
                            "fetched": True,
                            "agreement": False,
                            "relevance": round(_relevance_overlap(primary, title + "\n" + text), 3),
                        }
                    )
                if dropped:
                    gaps.append(
                        f"本地 RAG 返回 {dropped} 条与问题词面不重叠的证据已丢弃"
                        f"（门槛：命中≥{RAG_MIN_HITS} 个查询词元且覆盖率≥{RAG_MIN_OVERLAP:.0%}）"
                        f"：本地语料可能没有相关内容"
                    )
                for index, item in enumerate(evidence[:MAX_FACTS], start=1):
                    if not isinstance(item, dict):
                        continue
                    text = str(item.get("text") or item.get("snippet") or item.get("content") or "").strip()
                    if not text:
                        continue
                    if not _is_relevant(primary, (item.get("title") or "") + "\n" + text,
                                        min_overlap=RAG_MIN_OVERLAP, min_hits=RAG_MIN_HITS):
                        continue
                    facts.append(
                        {
                            "text": text[:MAX_FACT_CHARS],
                            "kind": "rag",
                            "numbers": _numbers_in(text),
                            "url": str(item.get("source") or item.get("url") or ""),
                            "domain": "local-rag",
                            "citation": str(item.get("citation") or f"R{index}"),
                        }
                    )
                if not kept:
                    gaps.append(
                        "本地语料里没有与问题相关的证据（全部被相关性门槛过滤）：需要联网或补充入库"
                    )
            else:
                gaps.append("本地 RAG 有响应但没有 evidence：问题可能超出语料范围，需要联网或补充入库")

    # 2) 多查询搜索（合并去重）
    search = web_search(question, n=16, use_cache=use_cache)
    cache_hits += 1 if search.get("cache_hit") else 0
    if not search.get("ok"):
        gaps.append(
            "web_search 失败（"
            + (search.get("error") or "unavailable")
            + "）："
            + (search.get("hint") or "检查 SearXNG/local-lite 与网络")
        )
    ranked = rank_results(search.get("results") or [])
    if not ranked:
        gaps.append("web_search 没有返回可用结果：换 2~4 组不同角度关键词重试，或改用本地 RAG")
    # 检索覆盖度自检：上游对多词查询常只匹配第一个词（已用 2 词窗口补搜缓解），
    # 但如果**连稀有词都没命中**，说明结果可能整体跑偏，必须说出来而不是装作查到了。
    coverage = _keyword_coverage(primary, ranked)
    if coverage is not None and coverage < KEYWORD_COVERAGE_MIN:
        gaps.append(
            f"检索结果对问题的关键词覆盖不足（{coverage:.0%} < {KEYWORD_COVERAGE_MIN:.0%}）："
            "上游可能只匹配了部分关键词，结果可能跑偏；换更短/更专的关键词重试"
        )
    domain_count = len({row["domain"] for row in ranked if row.get("domain")})
    if ranked and domain_count < 2:
        gaps.append(f"独立域名不足 2 个（当前 {domain_count} 个）：结论不能标为跨源一致，需要更多来源")

    # 3) 抓取 top N 正文（每域名最多 1 条，避免同站重复）
    try:
        fetch_count = max(0, min(int(fetch_top), MAX_FETCH_URLS))
    except (TypeError, ValueError):
        fetch_count = DEFAULT_FETCH_TOP
    fetch_targets = _pick_fetch_targets(ranked, fetch_count)
    fetched_pages: dict[str, dict[str, Any]] = {}
    if fetch_targets:
        fetch = web_fetch([row["url"] for row in fetch_targets], max_chars=max(800, int(budget_chars // max(1, len(fetch_targets)))), use_cache=use_cache)
        cache_hits += 1 if fetch.get("cache_hit") else 0
        if not fetch.get("ok"):
            gaps.append(
                "web_fetch 未能取到正文（"
                + (fetch.get("error") or fetch.get("hint") or "抓取失败")
                + "）：以下只有搜索摘要，视为未验证线索"
            )
        for page in fetch.get("pages") or []:
            if page.get("ok"):
                fetched_pages[str(page.get("url"))] = page
        failed_urls = [str(page.get("url")) for page in (fetch.get("pages") or []) if not page.get("ok")]
        if failed_urls:
            gaps.append(f"{len(failed_urls)} 个来源抓取失败：{', '.join(failed_urls[:3])}")
    elif fetch_count == 0:
        gaps.append("fetch_top=0：只做检索不抓正文，结论仅为线索")

    # 4) 组装来源（排序后的搜索结果 + 抓到的正文）与事实抽取
    fetched_pages_sorted: list[dict[str, Any]] = []
    for rank, row in enumerate(ranked):
        url = str(row.get("url") or "")
        page = fetched_pages.get(url)
        citation = f"S{rank + 1}"
        source_entry: dict[str, Any] = {
            "citation": citation,
            "source": str(row.get("provider") or "web"),
            "url": url,
            "domain": str(row.get("domain") or ""),
            "title": str(row.get("title") or "") or (str(page.get("title")) if page else ""),
            "snippet": str(row.get("snippet") or ""),
            "authority": float(row.get("authority") or 0.0),
            "found_by": list(row.get("found_by") or []),
            "trust": "T3",
            "fetched": bool(page),
            "chars": int(page.get("chars") if page else len(str(row.get("snippet") or ""))),
            "agreement": False,
        }
        if page:
            page = dict(page)
            page["citation"] = citation
            page["authority"] = source_entry["authority"]
            page["found_by"] = source_entry["found_by"]
            page["source"] = source_entry["source"]
            fetched_pages_sorted.append(page)
            source_entry["agreement"] = False
        sources.append(source_entry)

    facts = cross_source_agreement([*facts, *extract_facts(fetched_pages_sorted)])
    # 事实去重（同文本只保留一条，优先 agreement 的）
    facts.sort(key=lambda item: (not bool(item.get("agreement")), str(item.get("citation") or ""), str(item.get("text") or "")))
    deduped_facts: list[dict[str, Any]] = []
    seen_fact_text: set[str] = set()
    for fact in facts:
        key = _WS_RE.sub("", str(fact.get("text") or "")).lower()
        if key in seen_fact_text:
            continue
        seen_fact_text.add(key)
        deduped_facts.append(fact)
        if len(deduped_facts) >= MAX_FACTS:
            break
    facts = deduped_facts

    # 把 agreement 回填到来源
    agreed_citations = {
        citation
        for fact in facts
        if fact.get("agreement")
        for citation in ([fact.get("citation")] if isinstance(fact.get("citation"), str) else [])
    }
    for source in sources:
        source["agreement"] = str(source.get("citation") or "") in agreed_citations

    agreed_count = sum(1 for fact in facts if fact.get("agreement"))
    if facts and agreed_count == 0:
        gaps.append("没有 ≥2 独立域名一致的断言：以下 findings 均为单源线索，引用时必须标注未验证")
    if fetched_pages and not facts:
        gaps.append("已抓正文但未抽取到含数字/断言的句子：可降低 MIN_FACT_CHARS 或换更具体的查询")
    if not result.used_rag and (not search.get("ok") or len(ranked) < 2):
        gaps.append("未启用本地 RAG（use_rag=False）：内部知识可先用 rag_search/rag_agent 补充")

    result.sources = sources
    result.findings = facts
    result.gaps = _dedupe(gaps)
    result.cache_hits = int(cache_hits)
    result.ok = bool(search.get("ok") or sources)
    result.error = "" if result.ok else (search.get("error") or "研究流水线未取得来源")
    result.elapsed_ms = int((time.perf_counter() - started) * 1000)
    result.text = _render_text(result)
    # 便于上层显示；不属于 schema 字段，不进入 to_dict()
    try:
        result.hint = "" if result.ok else str(search.get("hint") or UNAVAILABLE_HINT)
    except (AttributeError, TypeError):  # pragma: no cover - dataclass 允许动态属性
        pass
    return result


def _pick_fetch_targets(ranked: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    """从排序结果里挑抓取目标：每个域名最多 1 条，跳过高权威度重复站。"""
    targets: list[dict[str, Any]] = []
    used_domains: set[str] = set()
    for row in ranked:
        if len(targets) >= count:
            break
        domain = str(row.get("domain") or "")
        if domain in used_domains:
            continue
        used_domains.add(domain)
        targets.append(row)
    return targets


def _render_text(result: ResearchResult) -> str:
    """把 ResearchResult 渲染成可粘贴的引用文本（只陈述已有证据，不补充事实）。"""
    lines: list[str] = []
    lines.append(f"# 研究：{result.question or '（无问题）'}")
    lines.append("")
    lines.append(f"- 查询：{' / '.join(result.queries) or '（空）'}")
    lines.append(f"- 来源：{len(result.sources)} 条（独立域名 {len({item.get('domain') for item in result.sources if item.get('domain')})} 个）")
    lines.append(f"- 事实：{len(result.findings)} 条（跨源一致 {sum(1 for item in result.findings if item.get('agreement'))} 条）")
    lines.append(f"- 本地 RAG：{'已启用' if result.used_rag else '未启用'}；缓存命中 {result.cache_hits} 次；耗时 {result.elapsed_ms}ms")
    lines.append("")
    if result.sources:
        lines.append("## 来源")
        for item in result.sources[:10]:
            lines.append(
                f"- [{item.get('citation')}] {item.get('title') or item.get('url')} — {item.get('url')} "
                f"（域名 {item.get('domain')}，权威度 {item.get('authority')}，抓正文={'是' if item.get('fetched') else '否'}）"
            )
        lines.append("")
    if result.findings:
        lines.append("## 事实（agreement=True 才是 ≥2 独立域名一致）")
        for item in result.findings[:12]:
            flag = "一致" if item.get("agreement") else "单源未验证"
            lines.append(f"- [{flag}] {item.get('text')}（{item.get('citation') or item.get('url')}）")
        lines.append("")
    if result.gaps:
        lines.append("## 缺口 / 下一步")
        for item in result.gaps:
            lines.append(f"- {item}")
        lines.append("")
    if not result.ok:
        lines.append(f"## 失败\n- {result.error}\n")
        hint = getattr(result, "hint", "")
        if hint:
            lines.append(f"- 提示：{hint}\n")
    return "\n".join(lines).strip() + "\n"


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


__all__ = [
    "ASSERTION_HINTS",
    "AUTHORITY_DEFAULT",
    "AUTHORITY_DOMAIN_CAP",
    "AUTHORITY_MULTI_QUERY_BONUS",
    "AUTHORITY_SUBDOMAIN_BONUS",
    "AUTHORITY_POSITION_BONUS",
    "AUTHORITY_TLD_WEIGHTS",
    "AUTHORITY_WEIGHTS",
    "CACHE_TTL_SECONDS",
    "MAX_FACTS",
    "MAX_FETCH_URLS",
    "MAX_QUERIES",
    "TEXT_AGREEMENT_THRESHOLD",
    "authority_score",
    "cross_source_agreement",
    "extract_facts",
    "rank_results",
    "research",
    "web_fetch",
    "web_search",
]
