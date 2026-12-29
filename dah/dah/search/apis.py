"""官方 API 直连检索（绕开 Bing 的召回瓶颈）。

## 为什么需要这一层（2026-11-21 实测）

本机只剩 Bing 一家网页引擎，而 Bing CN 对长英文技术句会做错误重写：
`rust borrow checker lifetime error` 只回「Rust 教程 / Rust on Steam」。
这类**召回**失败重排救不回来。但同一时刻实测这些官方 API 全部可用。

## 2026-11-22 16:00 重测后的源状态（这一版的核心变更）

「可用源」是会死的。上表中曾经的主力 StackExchange 现在整条 IP 被配额封死，
而每轮检索仍然会给它发请求、白等一次往返。所以这一版的规矩是：
**死源在发请求之前就跳过**（`ENGINES` 声明 `gate`，由 `_gate()` 判定）。

| 源 | 实测 | 现在怎么做 |
|---|---|---|
| `api.stackexchange.com/2.3/search/advanced` | `400 {"error_name":"throttle_violation"}`，配额封到 7.8 小时后；本轮复测直接 `429 error code: 1015` | **默认不发请求**；仅 `DAH_SE_STACK=1` 启用；一旦收到 `throttle_violation` 就按响应里的剩余秒数写**进程内冷却**，冷却期内连开关一起无视 |
| `api.openalex.org` | `429 Insufficient budget`（无 key 走共享预算） | 默认关闭；仅 `DAH_OPENALEX_KEY` 存在时启用 |
| `api.semanticscholar.org/graph/v1` | `429 Too Many Requests` | 默认关闭；仅 `DAH_S2_KEY` 存在时启用 |
| `api.github.com/search/code` | `401 Requires authentication` | 无 `DAH_GITHUB_TOKEN` 时**直接跳过**，一个请求都不发 |
| `api.github.com/search/issues` | `200`（实测 29 条） | 保留 |
| `api.github.com/search/repositories` | `200`，`phase vocoder` → 247 条 | **新增 `ghrepos`**（实测把 `lewark/pvc`、`ejarmand/looper` 挖出来了） |
| `api.crossref.org/works` | `200`，JSON | **新增 `crossref`**（实测命中本领域正典 `Phase-vocoder: about this phasiness business`） |
| `doaj.org/api/search/articles` | `200`，JSON，8 条 | **新增 `doaj`**（开放获取论文，带 abstract） |
| `hn.algolia.com/api/v1/search` | `200`，JSON `hits[]` | **新增 `hn`**（社区讨论源） |
| MDN / npm / crates / PyPI / arXiv / MS Learn | 均 `200` | 保留 |

## 两个实测抓到的解析陷阱（不是猜的，是探针输出）

1. **arXiv 的 `all:` 是 OR 语义**。`search_query=all:phase vocoder phasiness` 会被拆成
   `all:phase OR all:vocoder OR all:phasiness`，回的是自旋波/铁磁相变这类完全无关的论文；
   改成 `all:phase AND all:vocoder AND all:phasiness` 才回
   `A Phase Vocoder based on Nonstationary Gabor Frames` / `Revisiting Vocos: That Phasiness Business`。
   所以 `fetch_arxiv` 先用 AND 连接，0 条才退回短语查询。
2. **GitHub 仓库搜索是 AND，且很脆**。`phase vocoder phasiness` → `total_count=0`，
   `phase vocoder` → `247`。所以 `fetch_ghrepos` 会**逐级减词**，且只在上一级 0 条时才多花一次请求。

## 路由而非全查

每个源都有自己的语言/领域边界，全查既慢又噪声大。`route_engines()` 按查询特征
确定性选 1~3 个源；中文占比 ≥35% 时**一个英文源都不用**，直接交给 SearXNG。

路由与可用性是**两层**，别混在一起：
- `route_engines()` 只回答「这个话题该问谁」（保持纯函数，便于测试与复用）；
- `search_apis()` 再叠一层 `_gate()` 判「现在能不能问」，跳过原因如实写进 `errors`
  （`skipped:disabled-by-default` / `skipped:missing-key` / `cooldown:Ns`，**不写成失败**）。

## 配额与延迟（诚实边界）

- StackExchange 无 key：300 次/天；现在多数时候连 400/429 都拿不到配额
- GitHub 搜索无 token：10 次/分钟（实测连打几次就 `403 rate limit exceeded`）；设
  `DAH_GITHUB_TOKEN` 提到 30 次/分钟
- 每个源独立 timeout（`ENGINE_TIMEOUT_CAP`，6~12s）并**并发**跑，总延迟 ≈ 最慢那个源；
  窄源（pypi）另有整源墙钟预算，不允许它把整次检索拖长
- 其他源无公开硬限，但都要限速：本层有 TTL 缓存（`dah/search/cache.py`）

## 百科类（不要新增「猜页面名」的源）

`en.wikipedia.org` 本机被墙；`handwiki.org` 是 Wikipedia 镜像，实测
`https://handwiki.org/wiki/<PageName>` → `200` / 66802 字节。但**没有搜索 API**，
必须页面名已知才能用 —— 所以这里不注册「手拼页面名去试」的源（那是伪检索，
命中率取决于猜得准不准），只在 `describe()` 的 `notes` 里留提示。
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from . import cache
from .hit import Hit, cjk_ratio, informative

UA = "DAH/1.0 (local deterministic agent kernel; +https://localhost)"
MAX_BYTES = 600_000
DEFAULT_TIMEOUT = 9.0


class SourceError(RuntimeError):
    """上游错误：带可执行的下一步建议。

    `body` 保留上游错误原文（截断），排查限流/配额时比状态码有用得多。
    """

    def __init__(self, engine: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.engine = engine
        self.hint = hint
        self.body = ""


#: 这个源现在能不能直接发请求。`""` = 可以；其他值是跳过原因（写`errors`）
#: - `""`    免密钥、默认启
#: - `"env"` 默认关闭，需要环境变量开关（死源专用
#: - `"key"` 必须有凭据，否则请求必然失败01/429），不如一个字节都不发
@dataclass(frozen=True)
class Engine:
    """一个直连源的元数据。`weight` 参与融合排序（0~1，越大越可信）。"""

    name: str
    label: str          # 给人看的名字（help/capability 用）
    weight: float
    good_at: str        # 什么时候该用它（路由说明）
    needs: str = ""     # 需要的凭据（空=不需要）
    gate: str = ""      # 可用性门槛："" / "env" / "key"
    switch: str = ""    # 打开它的环境变量名（gate 非空时有效）
    note: str = ""      # describe() 里给用户看的补充说明


#: 进程内冷却：name (恢复monotonic 时刻, 原始秒数, 原因)
#: StackExchange `throttle_violation` 会明确告诉我们要等多少秒（实28039s），
#: 读到就照它设，比「每轮再试一次再被拒」省一整个往返
_COOLDOWN: dict[str, tuple[float, int, str]] = {}

#: 默认冷却时长（秒）：上游只说29」不说等多久时用
COOLDOWN_DEFAULT = 900.0
COOLDOWN_DEFAULT_BY_ENGINE: dict[str, float] = {"se": 3600.0}

#: StackExchange 的配额提示：「more requests available in 28039 seconds」
_THROTTLE_SECONDS = re.compile(r"more requests available in\s+(\d+)\s*seconds", re.I)

#: 百科类提示（写进 describe() notes，不做猜页面名的伪检索）
_WIKI_NOTE = (
    "wikipedia 被墙（en.wikipedia.org / zh.wikipedia.org 均不可达，2026-11-22 实测）；"
    "百科类问题可考虑 handwiki 镜像 https://handwiki.org/wiki/<PageName>（实测 200/66KB），"
    "但页面名必须已知 —— 本层不做「猜页面名」式检索"
)

#: 注册表：name Engine（name 同时是结果里 `engines` 集合的标签）
ENGINES: dict[str, Engine] = {
    # ---- 实测已死 / 必须降级（默认一个请求都不发---
    "se": Engine("se", "Stack Overflow（StackExchange API）", 1.0,
                 "具体报错、API 用法、算法实现；有采纳答案的优先",
                 needs="DAH_SE_STACK=1", gate="env", switch="DAH_SE_STACK",
                 note="2026-11-22 实测配额被封（throttle_violation / HTTP 429 1015），默认关闭"),
    "openalex": Engine("openalex", "OpenAlex（学术图谱）", 0.84,
                       "论文引用网络/作者机构，学术检索的大盘",
                       needs="DAH_OPENALEX_KEY", gate="key", switch="DAH_OPENALEX_KEY",
                       note="无 key 走全 IP 共享预算，实测 429 Insufficient budget"),
    "s2": Engine("s2", "Semantic Scholar（Graph API）", 0.84,
                 "论文相关性排序与摘要",
                 needs="DAH_S2_KEY", gate="key", switch="DAH_S2_KEY",
                 note="无 key 实测 429 Too Many Requests"),
    "ghcode": Engine("ghcode", "GitHub 代码搜索", 0.8,
                    "直接找某个 API/函数在真实项目里的调用写法",
                    needs="DAH_GITHUB_TOKEN", gate="key", switch="DAH_GITHUB_TOKEN",
                    note="无 token 实测 401 Requires authentication；有 token 才用"),
    # ---- 保留（实测可用）----
    "gh": Engine("gh", "GitHub Issues/PR", 0.92,
                 "第三方库的行为差异、bug 讨论、版本破坏性变更"),
    "ghrepos": Engine("ghrepos", "GitHub 仓库搜索", 0.9,
                      "参考实现与同类项目（按仓库发现「别人是怎么做的」）",
                      note="AND 语义：长查询会 0 条，需逐级减词"),
    "mdn": Engine("mdn", "MDN Web Docs", 0.86,
                  "浏览器 API / JS / CSS / HTML（注意：问框架用法时它常回词汇表/概览页，别当一手文档）"),
    "mslearn": Engine("mslearn", "Microsoft Learn", 0.95, "Windows / Azure / .NET / PowerShell"),
    "npm": Engine("npm", "npm registry", 0.8, "JS 包选型与用法"),
    "crates": Engine("crates", "crates.io", 0.8, "Rust crate 选型与文档地址"),
    "pypi": Engine("pypi", "PyPI（Python 包索引）", 0.9,
                   "Python 第三方库的版本/安装/用法；问到某个库名时直接命中包主页"),
    # ---- 新增026-11-22 实测可用---
    "crossref": Engine("crossref", "Crossref（DOI 学术出版元数据）", 0.88,
                       "论文正典/DOI/期刊出处；问「这个说法最早出自哪篇」时最权威",
                       note=_WIKI_NOTE),
    "doaj": Engine("doaj", "DOAJ（开放获取期刊目录）", 0.74,
                   "开放获取论文全文入口（带摘要），补 Crossref 拿不到摘要的空白"),
    "arxiv": Engine("arxiv", "arXiv", 0.6,
                    "预印本/综述；注意 `all:` 是 OR 语义，长句会召回完全无关的论文（本层已改 AND）"),
    "hn": Engine("hn", "Hacker News（Algolia）", 0.68,
                 "社区讨论、实践踩坑、Show HN；非权威但常有一手经验与选型观点",
                 note=_WIKI_NOTE),
}

#: `switch` 环境变量之外的显式开关判定（值形"1"/"true"/"yes" 视为开）
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "y"})


def _env_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _TRUE_VALUES


def _key_or_empty(name: str) -> str:
    return (os.getenv(name, "") or "").strip()


# ---------------------------------------------------------------------------
# 冷却（进程内；不死写—重启后上游通常也恢复了，没必要长期拉黑# ---------------------------------------------------------------------------
def set_cooldown(engine: str, seconds: float, why: str = "") -> int:
    """给某个源设冷却，返回实际生效的秒数。"""
    secs = max(1, int(seconds))
    _COOLDOWN[engine] = (time.monotonic() + secs, secs, why)
    return secs


def cooldown_remaining(engine: str) -> int:
    """还剩多少秒冷却（0 = 不在冷却）。过期的条目顺手清掉。"""
    row = _COOLDOWN.get(engine)
    if not row:
        return 0
    left = int(row[0] - time.monotonic())
    if left <= 0:
        _COOLDOWN.pop(engine, None)
        return 0
    return left


def reset_source_state() -> None:
    """清空冷却表（测试与「我就是要再试一次」时用）。"""
    _COOLDOWN.clear()


def _note_throttle(engine: str, status: int, body: str) -> int:
    """识别限流/配额，写冷却标记，返回冷却秒数（0 = 不是限流）。

    两种都要认：
    - StackExchange 的配额耗尽：`{"error_name":"throttle_violation",
      "error_message":"... more requests available in 28039 seconds"}`（HTTP 400）
    - 通用限流：`429` / `403 rate limit exceeded`（GitHub 无 token 时实测 403）
    """
    text = body or ""
    low = text.lower()
    throttled = (
        "throttle_violation" in low
        or status == 429
        or "rate limit" in low
        or "too many requests" in low
    )
    if not throttled:
        return 0
    match = _THROTTLE_SECONDS.search(text)
    if match:
        seconds = float(match.group(1))
    else:
        seconds = COOLDOWN_DEFAULT_BY_ENGINE.get(engine, COOLDOWN_DEFAULT)
    return set_cooldown(engine, seconds, f"HTTP {status}")


# ---------------------------------------------------------------------------
# HTTP（统一 UA / gzip / 大响应截/ 结构化错误）
# ---------------------------------------------------------------------------
def _http(url: str, *, timeout: float, engine: str,
          headers: dict[str, str] | None = None) -> tuple[bytes, dict[str, str]]:
    req_headers = {"User-Agent": UA, "Accept-Encoding": "gzip", "Accept": "application/json, */*"}
    req_headers.update(headers or {})
    req = urllib.request.Request(url, headers=req_headers)  # noqa: S310 - 端点全是固定 https
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read(MAX_BYTES)
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                import gzip

                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            meta = {k.lower(): v for k, v in resp.headers.items()}
            return raw, meta
    except urllib.error.HTTPError as exc:
        # 必须看 body：限流的原因和「还要等多少秒」只在 body 里（状态码只有 400/429）
        try:
            body = exc.read(4000).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读不body 不该盖掉原始错误
            body = ""
        _note_throttle(engine, int(exc.code), body)
        hint = {
            400: "参数不合法或配额封禁：先看 body 里的 error_name（throttle_violation=当日配额耗尽，别重试）",
            401: "需要认证：该源需要 token（见 describe() 的 needs），无凭据时本层会直接跳过",
            403: "被限流/拒绝：等 60s 再试；GitHub 可用 DAH_GITHUB_TOKEN 提高配额",
            422: "查询参数不合法：把报错原文简化成 2~4 个关键词再试",
            429: "限流：等 60s，或减少引擎数量（params.engines）；已自动进入冷却",
            503: "上游暂时不可用：稍后重试或换源",
        }.get(exc.code, f"检查 {url.split('?')[0]} 是否可访问")
        err = SourceError(engine, f"HTTP {exc.code} {exc.reason}", hint)
        err.body = body
        raise err from exc
    except Exception as exc:  # noqa: BLE001 - 网络类错误统一归类
        raise SourceError(engine, f"{type(exc).__name__}: {exc}",
                          "确认网络/代理状态；该源不可用时把 params.engines 换成别的源") from exc


def _json(url: str, *, timeout: float, engine: str,
          headers: dict[str, str] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    raw, meta = _http(url, timeout=timeout, engine=engine, headers=headers)
    try:
        return json.loads(raw.decode("utf-8", "replace")), meta
    except ValueError as exc:
        raise SourceError(engine, f"返回不是 JSON：{raw[:120]!r}", "换源或稍后重试") from exc


def _clean(text: str, limit: int = 240) -> str:
    """压缩空白并截断（结果会被塞进上下文，长度就是 token）。"""
    flat = " ".join((text or "").split())
    return flat[:limit]


_TAGS = re.compile(r"<[^>]+>")


def _plain(text: str) -> str:
    """去掉 JATS/HTML 标签（Crossref 的 abstract 常带 `<jats:p>` 之类）。"""
    return _clean(_TAGS.sub(" ", html.unescape(text or "")))


def _loose_band(score: float) -> float:
    """把「原始质量分」（回答数/下载量之类）压到 0~0.3 的附加带。"""
    if score <= 0:
        return 0.0
    return min(0.3, math.log10(1.0 + score) / 8.0)


def _first(value: Any) -> str:
    """Crossref/DOAJ 的字段经常是「单元素数组 or 字符串」，统一取字符串。"""
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


# ---------------------------------------------------------------------------
# 各源实现：签名统一 (question, timeout) -> (hits, quota)
# ---------------------------------------------------------------------------
def se_query_variants(question: str, *, max_variants: int = 3) -> list[str]:
    """StackExchange 的 `q` 对长句会返回 0 条（实测：整句 0 条，去掉修饰词后 1 条）。

    所以按「整句 → 前 3 个实词 → 前 2 个实词」降级，命中即停。
    这一步是必要的：`python zstandard stream_reader multi frame` 整句 0 条，
    而 `python zstandard stream_reader` 直接命中
    「Decompressing a remote zstandard-compressed file on the fly」。
    """
    terms = informative(question)
    out = [question.strip()]
    for count in (3, 2):
        if len(terms) >= count:
            candidate = " ".join(terms[:count])
            if candidate and candidate.lower() not in {item.lower() for item in out}:
                out.append(candidate)
    return out[:max_variants]


def _se_request(term: str, timeout: float) -> dict[str, Any]:
    params = {
        "order": "desc", "sort": "relevance", "q": term,
        "site": "stackoverflow", "pagesize": 5, "filter": "default",
    }
    url = "https://api.stackexchange.com/2.3/search/advanced?" + urllib.parse.urlencode(params)
    data, _ = _json(url, timeout=timeout, engine="se")
    # SE 有时 HTTP 200 body 里就是错误对象（400 之外的另一种形态）
    error_name = str(data.get("error_name") or "").lower()
    if error_name:
        _note_throttle("se", 200, json.dumps(data)[:2000])
        raise SourceError(
            "se", f"API 错误 {error_name}：{_clean(str(data.get('error_message') or ''), 160)}",
            "配额类错误别重试（已进入冷却）；换 gh / crossref 等源",
        )
    return data


def fetch_se(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    deadline = time.monotonic() + 5.0
    data: dict[str, Any] = {}
    tried: list[str] = []
    for variant in se_query_variants(question):
        tried.append(variant)
        data = _se_request(variant, timeout)
        if data.get("items"):
            break
        if time.monotonic() > deadline:
            break
    hits: list[Hit] = []
    for row in data.get("items") or []:
        link = str(row.get("link") or "")
        if not link:
            continue
        score = int(row.get("score") or 0)
        answered = bool(row.get("is_answered"))
        answers = int(row.get("answer_count") or 0)
        tags = ",".join(row.get("tags") or [])
        quality = 0.42 + (0.28 if answered else 0.04) + min(0.28, score / 45.0)
        hits.append(Hit(
            title=html.unescape(str(row.get("title") or "")),
            url=link, quality=min(1.0, quality), engines={"se"},
            snippet=_clean(f"{tags} · score={score} · answers={answers}"
                           + (" · accepted" if answered else "")),
        ))
    return hits, {"quota_remaining": data.get("quota_remaining"),
                  "variants_tried": len(tried)}


def _gh_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.getenv("DAH_GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_gh(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    params = {"q": question, "per_page": 5, "sort": "relevance", "order": "desc"}
    url = "https://api.github.com/search/issues?" + urllib.parse.urlencode(params)
    data, meta = _json(url, timeout=timeout, engine="gh", headers=_gh_headers())
    hits: list[Hit] = []
    for row in data.get("items") or []:
        link = str(row.get("html_url") or "")
        if not link:
            continue
        comments = int(row.get("comments") or 0)
        state = str(row.get("state") or "")
        quality = 0.5 + min(0.2, _loose_band(comments) / 1.5) + (0.08 if state == "closed" else 0.0)
        # 标题里补上 owner/repo：GitHub issue 标题本身常常不含库名（如「Feature request: allow decompress…」），
        # 于是相关性算不出来、被低相关页面压下去 —— 实测 `zstd python stream_reader` 这条就是这样沉底的。
        repo = _repo_of(link)
        raw_title = _clean(str(row.get("title") or ""), 200)
        title = f"{repo} · {raw_title}" if repo else raw_title
        hits.append(Hit(
            title=title, url=link,
            quality=min(1.0, quality), engines={"gh"},
            snippet=_clean(f"repo={repo} · issue · {state} · comments={comments} · "
                           + str(row.get("body") or "")),
        ))
    return hits, {"ratelimit_remaining": meta.get("x-ratelimit-remaining")}


def query_variants(question: str, *, max_variants: int = 3) -> list[str]:
    """按「整句 → 前 3 个实词 → 前 2 个实词」逐级减词（命中即停）。

    有两类源是**多词就搜不到**的，实测都踩过：
    - GitHub 仓库搜索是 AND 语义：`phase vocoder phasiness` → 0，`phase vocoder` → 247；
    - DOAJ 的 article search 同样逐词匹配：三词短语 → 0 条，`phase vocoder` → 12 条。
    所以调用方只在上一级 0 条时才发下一级（多一次请求就多一次延迟，不能无脑打满）。
    """
    terms = informative(question)
    out = [question.strip()]
    for count in (3, 2):
        if len(terms) >= count:
            candidate = " ".join(terms[:count])
            if candidate and candidate.lower() not in {item.lower() for item in out}:
                out.append(candidate)
    return [v for v in out if v][:max_variants]


def gh_repo_variants(question: str, *, max_variants: int = 3) -> list[str]:
    """GitHub 仓库搜索的减词链（见 `query_variants` 的说明）。保留此名给外部引用。"""
    return query_variants(question, max_variants=max_variants)



def fetch_ghrepos(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    headers = _gh_headers()
    hits: list[Hit] = []
    tried = 0
    total = 0
    for variant in gh_repo_variants(question):
        tried += 1
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": variant, "per_page": 5, "sort": "stars", "order": "desc"})
        data, _ = _json(url, timeout=timeout, engine="ghrepos", headers=headers)
        total = int(data.get("total_count") or 0)
        rows = data.get("items") or []
        if not rows:
            continue
        for row in rows[:5]:
            link = str(row.get("html_url") or "")
            full = str(row.get("full_name") or "")
            if not link:
                continue
            stars = int(row.get("stargazers_count") or 0)
            desc = _clean(str(row.get("description") or ""), 120)
            topics = ",".join((row.get("topics") or [])[:4])
            hits.append(Hit(
                title=_clean(f"{full} · {desc}" if desc else full, 200), url=link,
                quality=min(1.0, 0.58 + _loose_band(stars)), engines={"ghrepos"},
                snippet=_clean(f"repo={full} · ★{stars} · {row.get('language') or '-'}"
                               f" · {topics} · {desc}"),
            ))
        break  # 这一级有结果就不再减词（省一次请求）
    return hits, {"variants_tried": tried, "total_count": total}


def fetch_mdn(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    params = {"q": question, "locale": "en-US"}
    url = "https://developer.mozilla.org/api/v1/search?" + urllib.parse.urlencode(params)
    data, _ = _json(url, timeout=timeout, engine="mdn")
    hits: list[Hit] = []
    for row in (data.get("documents") or [])[:5]:
        path = str(row.get("mdn_url") or "")
        if not path:
            continue
        hits.append(Hit(
            title=_clean(str(row.get("title") or ""), 200),
            url="https://developer.mozilla.org" + path, quality=0.92, engines={"mdn"},
            snippet=_clean(str(row.get("summary") or "")),
        ))
    return hits, {}


def fetch_mslearn(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    params = {"search": question, "locale": "en-us", "$top": 5}
    url = "https://learn.microsoft.com/api/search?" + urllib.parse.urlencode(params)
    data, _ = _json(url, timeout=timeout, engine="mslearn")
    hits: list[Hit] = []
    for row in (data.get("results") or [])[:5]:
        link = str(row.get("url") or "")
        if not link:
            continue
        hits.append(Hit(
            title=_clean(str(row.get("title") or ""), 200), url=link,
            quality=0.92, engines={"mslearn"},
            snippet=_clean(str(row.get("description") or "")),
        ))
    return hits, {}


def fetch_npm(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    url = "https://registry.npmjs.org/-/v1/search?" + urllib.parse.urlencode(
        {"text": question, "size": 5})
    data, _ = _json(url, timeout=timeout, engine="npm")
    hits: list[Hit] = []
    for row in (data.get("objects") or [])[:5]:
        pkg = row.get("package") or {}
        links = pkg.get("links") or {}
        link = str(links.get("npm") or links.get("homepage") or "")
        if not link:
            continue
        weekly = int((row.get("downloads") or {}).get("weekly") or 0)
        hits.append(Hit(
            title=_clean(f"{pkg.get('name')} — {pkg.get('version')}", 200), url=link,
            quality=min(1.0, 0.5 + _loose_band(weekly)), engines={"npm"},
            snippet=_clean(str(pkg.get("description") or "")),
        ))
    return hits, {}


def fetch_crates(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    url = "https://crates.io/api/v1/crates?" + urllib.parse.urlencode(
        {"q": question, "per_page": 5})
    data, _ = _json(url, timeout=timeout, engine="crates",
                    headers={"Accept": "application/json"})
    hits: list[Hit] = []
    for row in (data.get("crates") or [])[:5]:
        name = str(row.get("name") or "")
        link = str(row.get("documentation") or row.get("repository")
                   or f"https://crates.io/crates/{name}")
        downloads = int(row.get("downloads") or 0)
        hits.append(Hit(
            title=_clean(f"{name} {row.get('max_version') or ''}", 200), url=link,
            quality=min(1.0, 0.5 + _loose_band(downloads)), engines={"crates"},
            snippet=_clean(str(row.get("description") or "")),
        ))
    return hits, {}


def arxiv_query_terms(question: str, *, max_terms: int = 4) -> list[str]:
    """arXiv 的检索词（几个实词就够；词越多 AND 越窄，容易 0 条）。"""
    terms = [tok for tok in informative(question) if tok.isascii()][:max_terms]
    return terms or [question.strip()]


def arxiv_search_query(question: str) -> str:
    """拼 `all:a AND all:b`（**不是** `all:a b`）。

    实测（2026-11-22）`all:phase vocoder phasiness` 会被 arXiv 解释成
    `all:phase OR all:vocoder OR all:phasiness`，返回自旋波/铁磁相变那类完全无关的论文；
    AND 连接才回该领域的真论文。这个函数被单独抽出来是为了能被单测钉住。
    """
    return " AND ".join(f"all:{term}" for term in arxiv_query_terms(question))


def fetch_arxiv(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    attempts = (
        arxiv_search_query(question),          # AND：精确
        f'all:"{question.strip()}"',           # 短语：AND 太窄时的退路
    )
    hits: list[Hit] = []
    tried = 0
    for search_query in attempts:
        tried += 1
        url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
            {"search_query": search_query, "max_results": 4})
        raw, _ = _http(url, timeout=timeout, engine="arxiv",
                       headers={"Accept": "application/atom+xml"})
        try:
            root = ET.fromstring(raw.decode("utf-8", "replace"))
        except ET.ParseError as exc:
            raise SourceError("arxiv", f"Atom 解析失败：{exc}", "换源") from exc
        for entry in root.findall("a:entry", ns)[:4]:
            link = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()
            if not link:
                continue
            hits.append(Hit(
                title=_clean(entry.findtext("a:title", default="", namespaces=ns), 200),
                url=link, quality=0.6, engines={"arxiv"},
                snippet=_clean(entry.findtext("a:summary", default="", namespaces=ns)),
            ))
        if hits:
            break
    return hits, {"variants_tried": tried}


def fetch_crossref(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """Crossref：DOI 与出版元数据（本领域正典文献就靠这条）。

    实测 `phase vocoder phasiness` → 第一条就是
    `Phase-vocoder: about this phasiness business`（DOI `10.1109/aspaa.1997.625603`）。
    Crossref 对任何 query 都会返回东西，所以只取前 6 条、由 `rank.fuse` 做相关性裁决。

    连续快打会被 429（实测连测七八次后开始拒），这是它「礼貌池」的预期行为：
    设 `DAH_CROSSREF_MAILTO` 挂上邮箱能进 polite pool，限流明显宽松。
    429 本身由 `_note_throttle` 转成冷却，不会每轮再白试一次。
    """
    params = {"query": question, "rows": 8,
              "select": "title,DOI,container-title,abstract"}
    mailto = _key_or_empty("DAH_CROSSREF_MAILTO")
    if mailto:
        params["mailto"] = mailto
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
    data, _ = _json(url, timeout=timeout, engine="crossref")
    items = ((data.get("message") or {}).get("items")) or []
    hits: list[Hit] = []
    for row in items[:6]:
        doi = str(row.get("DOI") or "").strip()
        title = _clean(_first(row.get("title")), 200)
        if not doi or not title:
            continue
        venue = _clean(_first(row.get("container-title")), 90)
        abstract = _plain(str(row.get("abstract") or ""))
        quality = 0.8 + (0.08 if abstract else 0.0)
        hits.append(Hit(
            title=title,
            # 固定 doi.org 解析地址：比出版商的直链稳定（后者常带机构代理前缀）
            url=f"https://doi.org/{urllib.parse.quote(doi, safe='/():.')}",
            quality=min(1.0, quality), engines={"crossref"},
            snippet=_clean(f"DOI {doi}" + (f" · {venue}" if venue else "")
                           + (f" · {abstract}" if abstract else "")),
        ))
    return hits, {"total": ((data.get("message") or {}).get("total-results"))}


def fetch_doaj(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """DOAJ：开放获取期刊论文（带 abstract，且多半能免费读全文）。

    实测 DOAJ 的 article search 对多词是**逐词匹配**：`phase vocoder phasiness`
    → 0 条，`phase vocoder` → 12 条。所以要像 GitHub 仓库搜索一样逐级减词，
    否则这个源对「带修饰词的真实提问」永远是 0 命中（等于白接）。
    """
    hits: list[Hit] = []
    tried = 0
    total: Any = None
    for variant in query_variants(question):
        tried += 1
        url = ("https://doaj.org/api/search/articles/"
               + urllib.parse.quote(variant.strip(), safe="") + "?pageSize=8")
        data, _ = _json(url, timeout=timeout, engine="doaj")
        total = data.get("total")
        rows = data.get("results") or []
        if not rows:
            continue
        for row in rows[:6]:
            bib = row.get("bibjson") or {}
            title = _clean(_first(bib.get("title")), 200)
            links = bib.get("link") or []
            link = ""
            if isinstance(links, list) and links:
                first = links[0]
                link = str((first or {}).get("url") or "") if isinstance(first, dict) else str(first)
            if not link:
                link = str(bib.get("doi") or "")
                if link and not link.startswith("http"):
                    link = f"https://doi.org/{link}"
            if not title or not link:
                continue
            journal = _clean(_first((bib.get("journal") or {}).get("title")), 80)
            abstract = _plain(str(bib.get("abstract") or ""))
            hits.append(Hit(
                title=title, url=link, quality=0.74, engines={"doaj"},
                snippet=_clean((f"{journal} · " if journal else "") + abstract),
            ))
        break  # 这一级有结果就不再减词（省一次请求）
    return hits, {"total": total, "variants_tried": tried}


def fetch_hn(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """Hacker News（Algolia）：社区讨论 / 实践踩坑 / Show HN。"""
    url = "https://hn.algolia.com/api/v1/search?" + urllib.parse.urlencode(
        {"query": question, "hitsPerPage": 8})
    data, _ = _json(url, timeout=timeout, engine="hn")
    hits: list[Hit] = []
    for row in (data.get("hits") or [])[:6]:
        # 评论命中的行没有 title，只有 story_title — 都取不到就是噪声，跳过
        title = _clean(str(row.get("title") or row.get("story_title") or ""), 200)
        # 讨论帖本身常常没有外链（Ask HN / 纯文本），那就指HN 自己的讨论页
        link = str(row.get("url") or row.get("story_url") or "")
        if not link:
            object_id = str(row.get("objectID") or "")
            link = (f"https://news.ycombinator.com/item?id={object_id}" if object_id else "")
        if not title or not link:
            continue
        points = int(row.get("points") or 0)
        comments = int(row.get("num_comments") or 0)
        author = str(row.get("author") or "")
        hits.append(Hit(
            title=title, url=link,
            # HN 是「舆论」不是「依据」：权重刻意压在 CDN 级，别让它盖过一手文档
            quality=min(1.0, 0.5 + _loose_band(points) / 2), engines={"hn"},
            snippet=_clean(f"HN 讨论 · {points} 分 · {comments} 评论"
                           + (f" · {author}" if author else "")),
        ))
    return hits, {"nbHits": data.get("nbHits")}


def fetch_openalex(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """OpenAlex（需要 key；无 key 时 `_gate()` 直接跳过，一个请求都不发）。"""
    params = {"search": question, "per-page": 5, "api_key": _key_or_empty("DAH_OPENALEX_KEY")}
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    data, _ = _json(url, timeout=timeout, engine="openalex")
    hits: list[Hit] = []
    for row in (data.get("results") or [])[:5]:
        title = _clean(str(row.get("display_name") or ""), 200)
        doi = str(row.get("doi") or "")
        link = doi if doi.startswith("http") else str(row.get("id") or "")
        if not title or not link:
            continue
        year = row.get("publication_year")
        hits.append(Hit(
            title=title, url=link, quality=0.8, engines={"openalex"},
            snippet=_clean(f"OpenAlex · {year or '-'} · cited_by={row.get('cited_by_count')}"),
        ))
    return hits, {}


def fetch_s2(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """Semantic Scholar（需要 key；`x-api-key` 头）。"""
    params = {"query": question, "limit": 5, "fields": "title,abstract,url,year"}
    url = ("https://api.semanticscholar.org/graph/v1/paper/search?"
           + urllib.parse.urlencode(params))
    data, _ = _json(url, timeout=timeout, engine="s2",
                    headers={"x-api-key": _key_or_empty("DAH_S2_KEY")})
    hits: list[Hit] = []
    for row in (data.get("data") or [])[:5]:
        title = _clean(str(row.get("title") or ""), 200)
        link = str(row.get("url") or "")
        if not title or not link:
            continue
        hits.append(Hit(
            title=title, url=link, quality=0.78, engines={"s2"},
            snippet=_clean(f"S2 · {row.get('year') or '-'} · {row.get('abstract') or ''}"),
        ))
    return hits, {}


def fetch_ghcode(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """GitHub 代码搜索（需要 token；无 token 时 `_gate()` 跳过 —— 实测 401）。"""
    url = "https://api.github.com/search/code?" + urllib.parse.urlencode(
        {"q": question, "per_page": 5})
    data, _ = _json(url, timeout=timeout, engine="ghcode", headers=_gh_headers())
    hits: list[Hit] = []
    for row in (data.get("items") or [])[:5]:
        link = str(row.get("html_url") or "")
        if not link:
            continue
        repo = str((row.get("repository") or {}).get("full_name") or "")
        hits.append(Hit(
            title=_clean(f"{repo} · {row.get('path') or ''}", 200), url=link,
            quality=0.72, engines={"ghcode"},
            snippet=_clean(f"code · {repo} · {row.get('path') or ''}"),
        ))
    return hits, {}


def _repo_of(link: str) -> str:
    """从 GitHub 链接里取 `owner/repo`（取不到返回空串）。"""
    try:
        parts = [item for item in urllib.parse.urlsplit(link).path.split("/") if item]
    except ValueError:
        return ""
    if len(parts) >= 2 and parts[0] not in ("orgs", "users", "search"):
        return f"{parts[0]}/{parts[1]}"
    return ""


#: PyPI 没有「全文搜的稳定 JSON 接口，但**包名精确查询**非常好用
#: 用户的库里往往直接带着包名（zstd / pandas / requests），一GET 就能拿到包主页，
#: 这比指望 Bing 把英文长句改写成对的文档页可靠得多
#: 官方 pypi.org 实测 3.5s 且偶发连接重置，所以先走中科大镜像27ms，版本与官方一致；
#: 清华镜像版本落后，不用）
#: 镜像顺序*实测响应时间**排（2026-11-22 连测两次）：
#: tuna 97~106ms 稳定命中；ustc 直接返回 HTTPError（JSON 路径已失效，别再放前面，
#: 否则每次都在这里失败一次再回退，白白多1 秒多）；pypi.org 时快时慢85ms~7.3s）
#: tuna 的版本号会略滞后官方，所以展示上标明「镜像版本，最新以 pypi.org 为准」
_PYPI_URLS = (
    "https://pypi.tuna.tsinghua.edu.cn/pypi/{name}/json",
    "https://pypi.org/pypi/{name}/json",
)

#: 这些词不可能是包名（问了也白问），先剔掉再拿候选去查，省请求也少误命中
_PKG_STOP = frozenset({
    "python", "example", "examples", "error", "errors", "how", "howto", "what", "why",
    "use", "using", "usage", "with", "without", "and", "the", "for", "from", "into",
    "install", "installing", "package", "packages", "library", "libraries", "module",
    "tutorial", "docs", "documentation", "doc", "guide", "best", "vs", "difference",
    "compress", "decompress", "compression", "stream", "reader", "writer", "file",
    "files", "read", "write", "load", "save", "open", "close", "get", "set", "run",
    "version", "versions", "release", "support", "issue", "issues", "bug", "fix",
    "not", "found", "exception", "traceback", "stack", "overflow", "python3",
})


#: PyPI 引擎的硬预算：包名查询是「锦上添花」，**绝对不许占用主检索的时间**
#: 实测026-11-22）同一个镜像有500ms、有12s 超时；按单请求超时累加会串成十几秒，
#: 所以这里用**整源墙钟预算**：超过就不再试下一个候镜像，宁可直接放弃这条源
PYPI_BUDGET = 2.5
PYPI_PER_REQUEST = 2.0


def _pkg_candidates(question: str) -> list[str]:
    """从问题里挑**最像 PyPI 包名**的一个 token。

    只取 1 个（曾经取 2 个）：每个候选 × 每个镜像都是一次 HTTP，
    实测镜像抖动时两个候选能把这条源拖到 5 秒以上；而第一个候选不准时，
    第二个也基本救不回来（用户问的包名通常就是第一个实词）。
    """
    tokens = re.findall(r"[a-z0-9][a-z0-9_.-]{1,40}", english_query(question).lower())
    for token in tokens:
        if token in _PKG_STOP:
            continue
        if token.endswith(".py") or token.startswith("http"):
            continue
        return [token]
    return []


#: 只读响应N 字节：PyPI `info`（name/version/summary）是 JSON *第一个块**
#: 而完整响应含全部 release 历史，经常超`MAX_BYTES`(600KB) 被截—截断JSON 解析必失败，
#: 于是每次都在这里失败再回退到慢镜像。实测这就是 pypi 源要 5 秒、还时不0 命中的真因
PYPI_HEAD_BYTES = 160_000


def _pypi_meta(url: str, *keys: str, timeout: float) -> dict[str, str]:
    """从 PyPI JSON 的**开头部分**取指定字段（不整包解析，拒绝被大响应拖死）。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json, */*", "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定 https
        raw = resp.read(PYPI_HEAD_BYTES)
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            import gzip

            try:
                raw = gzip.decompress(raw + resp.read())  # 截断的 gzip 解不了，退回部分解
            except OSError:
                raw = b""
    text = raw.decode("utf-8", "replace")
    found: dict[str, str] = {}
    for key in keys:
        match = re.search(rf'"{re.escape(key)}"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        if match:
            try:
                found[key] = json.loads(f'"{match.group(1)}"')
            except ValueError:
                found[key] = match.group(1)
    return found


def fetch_pypi(question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    """按候选包名精确查 PyPI，命中就返回包主页（版本 + 官方 summary）。

    整源有墙钟预算（`PYPI_BUDGET`）：超了就返回已有结果/空结果，绝不拖住整次检索。
    """
    hits: list[Hit] = []
    deadline = time.perf_counter() + min(float(timeout or PYPI_BUDGET), PYPI_BUDGET)
    for name in _pkg_candidates(question):
        for template in _PYPI_URLS:
            remaining = deadline - time.perf_counter()
            if remaining < 0.8:  # 剩不到一次最小请求的时间就别试了
                return hits, {"skipped": "budget"}
            try:
                info = _pypi_meta(template.format(name=urllib.parse.quote(name)),
                                  "name", "version", "summary", "home_page",
                                  timeout=min(remaining, PYPI_PER_REQUEST))
            except SourceError:
                continue
            except Exception:  # noqa: BLE001 - 网络/解析异常都只算这个源没结果
                continue
            official = str(info.get("name") or "")
            if not official or official.lower() != name:
                continue
            version = str(info.get("version") or "")
            summary = str(info.get("summary") or "")
            homepage = str(info.get("home_page") or "")
            quality = 0.72 + (0.12 if summary else 0.0) + (0.06 if homepage else 0.0)
            hits.append(Hit(
                title=_clean(f"{official} — {version} — {summary}".strip(), 200),
                # URL 固定pypi.org 官方页：镜像只用来取元数据，引用要给可长期访问的地址
                url=f"https://pypi.org/project/{official}/",
                quality=min(1.0, quality), engines={"pypi"},
                snippet=_clean(f"PyPI 包 · 镜像版本 {version}（最新以 pypi.org 为准）· {summary}", 200),
            ))
            break  # 这个包名已经命中，同一个包里不用再试第二个镜像
    return hits, {}


FETCHERS: dict[str, Callable[[str, float], tuple[list[Hit], dict[str, Any]]]] = {
    "se": fetch_se, "gh": fetch_gh, "ghrepos": fetch_ghrepos, "ghcode": fetch_ghcode,
    "mdn": fetch_mdn, "mslearn": fetch_mslearn, "npm": fetch_npm, "crates": fetch_crates,
    "arxiv": fetch_arxiv, "pypi": fetch_pypi, "crossref": fetch_crossref,
    "doaj": fetch_doaj, "hn": fetch_hn, "openalex": fetch_openalex, "s2": fetch_s2,
}


# ---------------------------------------------------------------------------
# 可用性门槛：死源*发请求之*就跳# ---------------------------------------------------------------------------
def _gate(name: str, *, explicit: bool = False) -> str:
    """返回跳过原因（空串 = 现在可以请求）。

    判定顺序很重要：
    1. **冷却优先**：上游刚说过「还要等 28039 秒」，此时连开关都不该顶掉它；
    2. 需要凭据但没凭据 → `missing-key`（发了也是 401/429，纯白付延迟）；
    3. 默认关闭的死源 → `disabled-by-default`；显式 `engines=[...]` 点名时放行
       （用户明确要这个源，属于他自己的选择；默认路径仍然一个请求都不发）。
    """
    left = cooldown_remaining(name)
    if left:
        return f"cooldown:{left}s"
    meta = ENGINES.get(name)
    if meta is None:
        return "unknown"
    if meta.gate == "key":
        if not _key_or_empty(meta.switch):
            return "skipped:missing-key"
        return ""
    if meta.gate == "env":
        if explicit or _env_on(meta.switch):
            return ""
        return "skipped:disabled-by-default"
    return ""


def engine_status(name: str) -> str:
    """`describe()` 用的四态：ok / disabled-by-default / needs-key / cooldown。"""
    meta = ENGINES.get(name)
    if meta is None:
        return "unknown"
    if cooldown_remaining(name):
        return "cooldown"
    if meta.gate == "key" and not _key_or_empty(meta.switch):
        return "needs-key"
    if meta.gate == "env" and not _env_on(meta.switch):
        return "disabled-by-default"
    return "ok"


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
def _mentions(text: str, words: tuple[str, ...]) -> list[str]:
    """英文按词边界匹配，中文按子串匹配（避免 "js" 命中 "json"）。"""
    found: list[str] = []
    for word in words:
        if any("\u4e00" <= ch <= "\u9fff" for ch in word):
            if word in text:
                found.append(word)
        else:
            start = 0
            while True:
                idx = text.find(word, start)
                if idx < 0:
                    break
                before = text[idx - 1] if idx else " "
                after = text[idx + len(word)] if idx + len(word) < len(text) else " "
                if not (before.isalnum() or before in "_-") and not (after.isalnum() or after == "_"):
                    found.append(word)
                    break
                start = idx + 1
    return found


def english_query(question: str) -> str:
    """抽出可用来打英文 API 的关键词（只保留 ASCII 实词）。

    中文问句里常夹着英文技术名词（`怎么在 docker compose 里加 healthcheck`），
    这时不该整句丢掉，也不该把中文喂给 Stack Overflow——取英文子集最有效。
    """
    terms = [tok for tok in informative(question) if tok.isascii() and len(tok) >= 2]
    return " ".join(terms[:6])


#: 中文占比达到这个值就算"中文查询"，英文源必须给出**技术实体**才放行
_CJK_DOMINANT = 0.35

#: 通用英文词/文件后缀/数字：出现在中文查询里**不代表**该问英文源。
#: 实测踩坑：`高考数学试卷 pdf` 的 `pdf`、`2024 新课标 I 卷` 的 `2024` 都触发了英文源，
#: 结果拿"pdf"/"2024" 去打 github/mdn/crossref，返回的全是无关内容。
_GENERIC_EN = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "json", "zip",
    "rar", "png", "jpg", "jpeg", "gif", "mp3", "mp4", "avi", "html", "xml", "md",
    "word", "excel", "powerpoint", "wps", "et", "pdf版", "pdf版下载",
    "download", "downloads", "file", "files", "online", "free", "best", "new", "top",
    "pdfs", "paper", "papers", "exam", "exams", "test", "tests", "question", "questions",
    "answer", "answers", "school", "student", "teacher", "book", "books", "video",
    "www", "http", "https", "com", "cn", "net", "org", "html5",
    # 中文查询里常见的英文"版本/年份/集合"类词
    "vol", "no", "all", "full", "edition", "version", "year", "years", "grade",
})


def _is_technical_token(token: str) -> bool:
    """这个 ASCII token 是否像"真技术实体"（值得问英文源）。

    判否：纯数字、年份、通用英文词/后缀、过短。
    判定：其余都算（python/docker/rust/asyncio/phase_detector 等）。
    """
    low = str(token or "").strip().lower()
    if len(low) < 2:
        return False
    if low.isdigit():                       # 2024 / 1500
        return False
    if low in _GENERIC_EN:                  # pdf / download / exam
        return False
    if re.fullmatch(r"[0-9]+[a-z]?", low):   # 1080p / 4k
        return False
    return True


#: 路由关键词（中文按子串，英文按词边界）
_SIG_ERROR = ("error", "exception", "traceback", "panic", "segfault", "undefined",
              "cannot", "failed", "failure", "throws", "crash", "not found",
              "报错", "错误", "异常", "失败", "崩溃", "不工作", "修复")
_SIG_RUST = ("rust", "cargo", "crate", "borrow", "lifetime", "tokio", "serde", "rustc")
_SIG_JS = ("javascript", "typescript", "node", "npm", "deno", "bun", "react", "vue",
           "svelte", "css", "html", "dom", "fetch", "promise", "webpack", "vite",
           "浏览器", "前端")
_SIG_MS = ("windows", "azure", "dotnet", ".net", "powershell", "win32", "wpf",
           "winui", "iis", "hyper-v", "csharp", "visual studio", "注册")
_SIG_PY = ("python", "pip", "pypi", "asyncio", "pandas", "numpy", "django", "fastapi",
           "flask", "pytest")
_SIG_ACADEMIC = ("paper", "arxiv", "survey", "benchmark", "state of the art", "literature",
                 "algorithm", "theorem", "proof", "preprint", "conference", "journal",
                 "doi", "论文", "综述", "文献", "算法")
#: 规范/标准/协议号：这类问题的答案在规范与论文里，不在问答社区
_SIG_SPEC = ("rfc", "rfc-", "pep", "iso-", "iec", "ieee", "itu", "w3c", "whatwg",
             "spec", "specification", "protocol", "standard", "stanford",
             "规范", "标准", "协议")
#: 「在挑库/选型」的信号：只有这类查询才值得crates.io
#: 反例（实测踩过）：「rust borrow checker lifetime error」命中了 _SIG_RUST
#: 于是也去crates.io，结docs.rs 的无关包polonius-the-crab / mimas 抢占 top1-3
#: 把真正该出现StackOverflow 答案挤掉了。语言概念问题不该问包仓库
_SIG_PACKAGE = ("crate for", "library", "libraries", "package", "alternative",
                "instead of", "which crate", "推荐", "选型", "哪个库", "库对比")

#: 通用技研究型问题的兜底三源（都是实200 且快的源）：
#: crossref 给权威书目、ghrepos 给参考实现、hn 给社区经验
#: 刻意**不含 arxiv**：它实测 10.9s，一旦进默认路径就把每次检索的地板抬到 10 秒
_TOPIC_FALLBACK = (("crossref", "通用技研究主题"), ("ghrepos", "仓库发现"), ("hn", "社区讨论"))


def route_engines(question: str, *, explicit: list[str] | None = None,
                  max_engines: int = 3) -> tuple[list[str], str]:
    """按查询特征选源。返回 `(引擎名列表, 选择理由)`；空列表=交给 SearXNG。

    保持**纯函数**：这里只回答「这个话题该问谁」，不判「现在能不能问」。
    可用性判定在 `search_apis()` 里叠加（`_gate()`），跳过原因写进 `errors`。
    """
    if explicit:
        chosen = [name for name in explicit if name in ENGINES][:max_engines]
        unknown = [name for name in explicit if name not in ENGINES]
        reason = f"显式指定 {chosen}"
        if unknown:
            reason += f"（忽略未知源 {unknown}）"
        return chosen, reason
    low = (question or "").lower()
    eq = english_query(question)
    if not eq:
        return [], f"没有英文实词（中文占比 {cjk_ratio(question):.0%}），英文源帮不上"
    # 中文明显占优时，**只有真正的技术实体**才值得问英文源（见模块 docstring：
    # 「中文占比 ≥35% 时一个英文源都不用」——原实现漏了这条，只看有没有英文实词）。
    #
    # 实测（2026-11-24）：`高考数学试卷 pdf` 里 `pdf` 是唯一 ASCII 词 → 触发英文源 →
    # 结果 top 是 github markitdown / mdn PDF 词条 / microsoft learn 合并 PDF，全跑偏；
    # `2024 新课标 I 卷 数学 试题 答案` 里 `2024` 触发 API → 拿"2024"去查 crossref，
    # 返回一堆 DOI 论文。中文查询被英文源污染，是"搜试卷很弱"的主因。
    cjk = cjk_ratio(question)
    if cjk >= _CJK_DOMINANT:
        technical = [term for term in eq.split() if _is_technical_token(term)]
        if not technical:
            return [], (f"中文占比 {cjk:.0%}（≥{_CJK_DOMINANT:.0%}）且英文只有通用词"
                        f"（{eq}），英文源帮不上")
        eq = " ".join(technical[:6])
    order: list[str] = []
    reasons: list[str] = []

    def add(name: str, why: str) -> None:
        if name not in order:
            order.append(name)
            reasons.append(why)

    if _mentions(low, _SIG_ERROR):
        add("se", "报错意图")
        add("gh", "报错意图")
    if _mentions(low, _SIG_RUST):
        # 只有「在挑库」时才查 crates；纯语言概念（borrow checker / lifetime / trait）
        # crates.io 只会拿到无关包页，反而污染 top3
        if _mentions(low, _SIG_PACKAGE):
            add("crates", "Rust 包选型")
        add("se", "Rust")
    if _mentions(low, _SIG_JS):
        add("mdn", "Web/JS")
        add("npm", "Web/JS")
    if _mentions(low, _SIG_MS):
        add("mslearn", "微软栈")
    if _mentions(low, _SIG_PY):
        add("se", "Python")
        # Python 技术问题常常直接带着包名（zstd/pandas/requests），
        # 精确查一次 PyPI 比指望搜索引擎改写英文长句可靠得多
        add("pypi", "Python 包")
    if _mentions(low, _SIG_ACADEMIC):
        add("arxiv", "学术")
        add("doaj", "开放获取")
    if not order:
        # 没有任何领域信号 = 一个「技术主题」（`phase vocoder phasiness` 这种），
        # 该问书目 + 参考实现 + 社区，而不是问答社区（那是给报错用的）
        for name, why in _TOPIC_FALLBACK:
            add(name, why)
    # 一个源往往不够：SE 只覆盖 Stack Overflow，GH 只覆盖 issue/PR，两边互补。
    # 实测 `python zstandard stream_reader multi frame` 时只有 gh 命中（SE 返回 0 条）。
    # 条件 <3 而不是 <2：pypi/crates 这类「按包名精确查」的源覆盖面很窄，
    # 只能回答「这个库是什么」，不能替代问答源兜底 —— 少一个源就是少一条命。
    # 补齐到调用方要的条数（而不是硬编码 3）：`search_apis()` 会拿**更长的候选表**
    # 逐个过可用性门槛，死源被跳过时空出的名额才有活源可以补上。
    # 调用方传默认 max_engines=3 时，这里的行为与旧的「补 3 个」完全一致。
    if len(order) < max_engines:
        for fallback, why in (("gh", "issue 讨论"), ("ghrepos", "补仓库源"),
                              ("crossref", "补书目源"), ("hn", "补社区源")):
            if fallback not in order:
                add(fallback, why)
                if len(order) >= max_engines:
                    break
    # 规范/学术意图要「优先」而不是「兜底」：这两类问题的答案在一手规范与论文里
    promote: list[str] = []
    if _mentions(low, _SIG_SPEC):
        promote.extend(["crossref", "doaj", "arxiv"])
        reasons.insert(0, "规范/标准")
    if _mentions(low, _SIG_ACADEMIC):
        for name in ("arxiv", "crossref", "doaj"):
            if name not in promote:
                promote.append(name)
    if promote:
        present = [name for name in promote if name in order]
        order = present + [name for name in order if name not in present]
    uniq_reasons: list[str] = []
    for item in reasons:
        if item not in uniq_reasons:
            uniq_reasons.append(item)
    return order[:max_engines], "、".join(uniq_reasons)


# ---------------------------------------------------------------------------
# 并发抓取（带缓存# ---------------------------------------------------------------------------
#: 网络类失败才值得重试（超连接被重DNS）；API 返回的数据问题重试没用，只会拖慢
_RETRY_HINTS = ("timed out", "timeout", "urlopen error", "connection reset",
                "connection aborted", "temporarily unavailable", "getaddrinfo", "eof occurred")
#: 一个源最多试几次（并行源同时挡，所以第二、三次几乎不增加总时延）
RETRIES = 3

#: 每个源的例外策略
#: - `pypi` 是「按包名精确查」，命中就一条、查不到也无所谓：它不该有能力把整次搜索拖20 秒
#:   实测镜像抖动3 次重× 9s 超时 = 21s，用户等不起（这条是被端到端实测抓出来的）
#: - `arxiv` 本身慢（10s+），重试同样只烧时间
#: - 新增的快源一*不重*（crossref/doaj/hn/npm/crates）：它们便宜且有多源兜底
#:   重试只会把「这个源抖动」放大成「整次检索超时」
ENGINE_RETRIES: dict[str, int] = {
    "pypi": 1, "arxiv": 1, "crossref": 1, "doaj": 1, "hn": 1, "npm": 1, "crates": 1,
    "mslearn": 2, "gh": 2, "ghrepos": 2, "ghcode": 1, "mdn": 2, "se": 2,
    "openalex": 1, "s2": 1,
}
#: 每源独立 timeout 上限~12s）：慢源不该因为别的源设9s 就被连坐
ENGINE_TIMEOUT_CAP: dict[str, float] = {
    "pypi": 4.0, "arxiv": 12.0, "crossref": 8.0, "doaj": 8.0, "hn": 7.0,
    "gh": 8.0, "ghrepos": 8.0, "ghcode": 8.0, "mdn": 7.0, "npm": 6.0,
    "crates": 7.0, "mslearn": 7.0, "openalex": 8.0, "s2": 8.0, "se": 8.0,
}


def _worth_retry(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in text for hint in _RETRY_HINTS)


def _fetch_one(name: str, question: str, timeout: float) -> tuple[list[Hit], dict[str, Any]]:
    key = cache.key_of("api", name, question)
    cached = cache.read(key)
    if cached is not None:
        rows = cached
        return ([Hit(title=r["title"], url=r["url"], snippet=r.get("snippet", ""),
                     engines=set(r.get("engines") or [name]),
                     quality=float(r.get("quality") or 0.5)) for r in rows], {"cached": True})
    # 实测教训：「rust borrow checker lifetime error」这一次里 se（StackOverflow）超时，
    # 于是最好的答案源整个消失，docs.rs 的无关包页顶上来，整条查询判错。
    # 官方 API 偶发抖动不该等于「放弃这个源」，所以对网络类失败重试；
    # 但重试必须按源设上限：pypi 这类窄源抖动时不该把整次搜索拖到 20 秒。
    attempts = max(1, int(ENGINE_RETRIES.get(name, RETRIES)))
    capped = min(timeout, ENGINE_TIMEOUT_CAP.get(name, timeout))
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            hits, quota = FETCHERS[name](question, capped)
        except BaseException as exc:  # noqa: BLE001 - 分类后再决定抛还是重试
            last = exc
            if attempt >= attempts or not _worth_retry(exc):
                raise
            time.sleep(0.25 * attempt)  # 线性退避，最0.75s
            continue
        cache.write(key, [{"title": h.title, "url": h.url, "snippet": h.snippet,
                           "engines": sorted(h.engines), "quality": h.quality} for h in hits])
        if attempt > 1:
            quota = {**quota, "retries": attempt - 1}
        return hits, quota
    raise last if last is not None else RuntimeError(f"{name}: 未知失败")


def search_apis(question: str, *, engines: list[str] | None = None,
                timeout: float = DEFAULT_TIMEOUT, max_engines: int = 3) -> dict[str, Any]:
    """并发查选中的源，返回合并后的原始候选（**未排序**，排序在 `rank.fuse`）。

    两阶段：先按查询特征路由（`route_engines`），再按可用性筛（`_gate`）。
    被跳过的源不占并发名额、不发请求，原因如实写进 `errors`。
    """
    explicit = list(engines) if engines else None
    # 显式点名时按用户给的数量截断；否则取完整候选表，才能用活源补上被跳过的名额
    names_all, reason = route_engines(
        question, explicit=explicit,
        max_engines=max_engines if explicit else len(ENGINES))
    if not names_all:
        return {"hits": [], "engines": [], "reason": reason, "errors": [], "quota": {}}
    # 中文问句只用英文子集去打英文 API（整句含中文SE/GH 只会返回 0 条）
    query = english_query(question) if cjk_ratio(question) >= 0.05 else question
    query = query.strip() or question

    names: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []
    for name in names_all:
        why = _gate(name, explicit=bool(explicit))
        if why:
            # 跳过 失败：写skipped:/cooldown: 前缀，别让上游抖动被误读源挂
            errors.append(f"{name}: {why}")
            skipped.append(name)
            continue
        names.append(name)
        if len(names) >= max_engines:
            break
    if not names:
        return {"hits": [], "engines": [], "reason": reason, "errors": errors,
                "quota": {}, "query": query}

    hits: list[Hit] = []
    quota: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        futures = {name: pool.submit(_fetch_one, name, query, timeout) for name in names}
        for name in names:  # 按路由顺序合并，保证确定性
            try:
                got, meta = futures[name].result()
            except SourceError as exc:
                errors.append(f"{name}: {exc}" + (f"（{exc.hint}）" if exc.hint else ""))
                continue
            except Exception as exc:  # noqa: BLE001 - 单源失败不影响其他源
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
            hits.extend(got)
            if any(k != "cached" for k in meta):
                quota[name] = {k: v for k, v in meta.items() if k != "cached"}
    if skipped:
        reason += f"（跳过 {len(skipped)} 个不可用源：{','.join(skipped)}）"
    return {"hits": hits, "engines": names, "reason": reason, "errors": errors,
            "quota": quota, "query": query}


def describe() -> list[dict[str, Any]]:
    """能力目录（help / capability 输出用）。

    `status` 四态：`ok` / `disabled-by-default` / `needs-key` / `cooldown`。
    调用方据此判断「这个源现在能不能指望」，而不是看名字就以为它在工作。
    """
    out: list[dict[str, Any]] = []
    for engine in ENGINES.values():
        row = {
            "name": engine.name, "label": engine.label, "weight": engine.weight,
            "good_at": engine.good_at, "needs": engine.needs or "无（免密钥）",
            "status": engine_status(engine.name),
        }
        if engine.gate:
            row["switch"] = engine.switch
        left = cooldown_remaining(engine.name)
        if left:
            row["cooldown_s"] = left
        if engine.note:
            row["notes"] = engine.note
        out.append(row)
    return out
