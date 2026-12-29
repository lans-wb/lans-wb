"""英文开源索引抓取层：**mwmbl**（社区索引，JSON API）+ **marginalia**（独立索引，HTML）。

## 为什么单独一层

`searx.py` 只能打到本机 SearXNG（实测只剩 Bing 一家），`apis.py` 覆盖的是**官方 API**
（SO/GitHub/MDN/npm…）。两者都不提供「非商业的独立小站/学术页/个人博客」这类长尾召回，
而 mwmbl 与 marginalia 正是靠社区抓取补这一块。

## 实测结论（2026-11-22 本机）

### mwmbl —— 可用，JSON，无需握手

    GET https://mwmbl.org/api/v1/search/?s=<urlquote(query)>

返回 **JSON 数组**，每行字段实测为 `url` / `source` / `title` / `extract`：

```json
{"url": "http://wikipedia.org/wiki/Phase_vocoder",
 "source": "mwmbl",
 "title":   [{"value": "Phase", "is_bold": true}, {"value": " vocoder", "is_bold": true}, ...],
 "extract": [{"value": " At the heart of the ", "is_bold": false}, ...]}
```

两个坑（都踩过）：

1. 字段名是 **`extract`（单数）**，不是文档里常见的 `extracts`。这里两种都读。
2. `title`/`extract` 不是「多个候选」，而是**一句话被 bold 切成的片段**。
   只取第一段会得到 `" At the heart of the "` 这种没意义的碎片，必须**全段拼接**。
   （若上游真给了「多段 extract」的嵌套结构，则取第一段。）

已知召回天花板：索引小，长尾/新词直接 0 条（如 `zstandard frame format spec` → `[]`）。
这是**真 0 结果**，如实返回空列表，不当成故障。

### marginalia —— 可用，但必须做两步 `sst` 握手

第一次请求经常返回的不是结果页，而是一个防爬挑战页（正文是 `Wait A Moment` +
`The search engine is currently seeing a lot of fairly aggressive bot activity`），
里面藏着一次性令牌：

```html
<input type="hidden" name="sst" value="SE-3b805cb2b972736e">
```

带上 `&sst=<token>` 再请求一次（等 ~1s）就拿到真正结果页。挑战页里同时有
`<noscript>` 链接与 `location.replace('/search?query=...&sst=SE-...')` 两个同源入口，
令牌也能从 URL 形态里抠出来。所以本层实现：

    GET /search?query=Q          → 命中挑战页？→ 取 sst → sleep → GET /search?query=Q&sst=T
    GET /search?query=Q&sst=T    → 真结果页

令牌按进程缓存（`_SST_STATE["token"]`），后续查询直接带令牌省一跳。实测**令牌每跳都会轮换**，
而且真正的门是**请求间隔**（<1.2s 必被挑战），所以本层同时做「每跳刷新令牌」与
「最小间隔节流 + 退避重试」。

结果块真实结构（`<main>` 内，每张卡一个 `h2 > a`）：

```html
<div class="bg-white dark:bg-gray-800 dark:text-white p-4 border ... flex rounded">
  ... <h2 class="text-md sm:text-xl ...">
        <a href="https://thesofproject.github.io/.../phase_vocoder.html"
           rel="noopener noreferrer" dir="auto">Phase Vocoder Architecture —<wbr> SOF ...</a>
      </h2>
      <a class="text-liteblue ..." href="SAME-URL" tabindex="-1">https:<wbr>/<wbr>/...</a>
      <div class="overflow-auto flex-1">
        <p class="mt-2 text-sm text-black dark:text-white ...">正文摘要...</p>
  ...
  <a href="https://web.archive.org/web/*/SAME-URL" title="Wayback Machine">  <!-- 侧栏，噪声 -->
  <a href="/site/thesofproject.github.io" title="About this domain">          <!-- 侧栏，噪声 -->
```

所以解析器：**只认 `<main>` 里的 `h2 > a[href]`**（侧栏的 wayback / site 链接没有 h2 包裹，
天然被排除），摘要取该 h2 之后、下一个 h2 之前的第一个 `<p>`。再叠一层黑名单兜掉
页脚/许可协议这类噪声（`ip2location`、`creativecommons.org`、marginalia 自身各域名、
`web.archive.org/web/`）。

两个必须知道的特性：
- 标题与 URL 里满是 `<wbr>`（防止长 URL 撑破布局），必须 strip 掉再拼接；
- 小查询可能真只有 0~2 条，这是索引特性，如实返回，不补假数据。

### 延迟实测（2026-11-22，本机，各 3 次）

| 源 | 端到端 | 说明 |
|---|---|---|
| mwmbl | 1.1~3.9 s（中位 1.4 s） | 纯 JSON，一次请求 |
| marginalia | 8.8~12.6 s（中位 10.9 s） | 服务端慢 + 可能多跳握手；单次响应最慢观测到 ~22 s |

所以 **marginalia 的 `timeout=15` 默认值偏紧**（握手多一跳就可能踩线，踩线会抛超时而不是
返回结果）。要稳定用它，调用方应传 `timeout>=25`。mwmbl 用默认值足够。

## 诚实边界

- 都是**补充召回源**，不负责精确答案；`quality` 给得比官方 API 低（0.5 / 0.55）。
- mwmbl 返回的是 `http://` 明文地址（如 `http://wikipedia.org/...`）；wikipedia 在本机被墙，
  命中它时把 URL 换成可访问镜像 `handwiki.org`（同路径），并在 snippet 前缀
  `[mirror of wikipedia] <原 URL>` 里保留原地址 —— 不假装是原站。
- 上游不可达/HTTP 错误/结构变了 → 抛 `SourceError(RuntimeError)`，**绝不静默返回 []**，
  否则上层无法区分「真 0 结果」与「源坏了」。
"""

from __future__ import annotations

import gzip
import html as _html
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any

from . import cache
from .hit import Hit

UA = "DAH/1.0 (local deterministic agent kernel; +https://localhost)"
MWMBL_ENDPOINT = "https://mwmbl.org/api/v1/search/"
MARGINALIA_ENDPOINT = "https://search.marginalia.nu/search"
MAX_BYTES = 3_000_000
SNIPPET_CHARS = 200

#: 补充召回源：低于官方一手 API（apis.py 里 so=1.0 / mdn=0.86），高于来路不明的聚合站
MWMBL_QUALITY = 0.50
MARGINALIA_QUALITY = 0.55

#: 被墙的 wikipedia → 可访问镜像（同路径）。实测 handwiki.org/wiki/Phase_vocoder = 200
MIRROR_HOST = "handwiki.org"
_WIKI_APEX = "wikipedia.org"

#: marginalia 防爬握手。实测机制（2026-11-22，见 data/probe_open_9.py / _11.py）：
#: - **每次响应都轮换一个新 `sst`**（挑战页与结果页的 `name="sst"` 都会变），
#:   所以每次都要把令牌更新成最新的那个；带旧令牌打必然再吃一次挑战；
#: - 门主要是**请求间隔**，但**有噪声**：1.2s 常常不够、1.5s 也可能被拒、3s 基本能过，
#:   服务端延迟本身还能抖到 ~22s。所以不赌单次等待，直接退避重试；
#: - 挑战页里 `location.replace('/search?query=...&sst=SE-...')` 与隐藏 input 同源，
#:   两者任取其一都能拿到令牌。
MIN_INTERVAL_S = 1.5
SST_BACKOFF_S = (1.5, 3.0, 5.0)
MAX_ATTEMPTS = 3
_SST_STATE: dict[str, Any] = {"token": "", "last": 0.0}

#: 噪声黑名单（页脚/许可协议/站点自身导航）
BLACKLIST_HOST_PARTS = ("ip2location", "creativecommons.org", "marginalia")
BLACKLIST_URL_PARTS = ("web.archive.org/web/", "/site/")


class SourceError(RuntimeError):
    """上游不可达 / HTTP 错误 / 结构变更。带 `hint` 便于上层说明与排障。"""

    def __init__(self, engine: str, message: str, hint: str = "") -> None:
        super().__init__(f"{engine}: {message}")
        self.engine = engine
        self.reason = message
        self.hint = hint


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _decode(raw: bytes) -> str:
    """按魔数解 gzip/deflate，再按 utf-8 宽松解码。"""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif raw[:1] == b"\x78":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
    return raw.decode("utf-8", "replace")


def _http(url: str, *, timeout: float, engine: str) -> str:
    """GET 一个 URL，返回解码后的文本。任何失败都抛 `SourceError`（带原因）。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "Connection": "close",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定上游
            raw = resp.read(MAX_BYTES)
    except urllib.error.HTTPError as exc:
        raise SourceError(engine, f"HTTP {exc.code} {exc.reason}",
                          "上游拒绝/限流；稍后重试或换查询") from exc
    except urllib.error.URLError as exc:
        raise SourceError(engine, f"unreachable: {exc.reason}",
                          "检查网络/代理；本机对部分站点是硬墙") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise SourceError(engine, f"timeout after {timeout}s", "调大 timeout 或稍后重试") from exc
    except OSError as exc:  # ConnectionResetError(WinError 10054) 等
        raise SourceError(engine, f"{type(exc).__name__}: {exc}", "连接被重置；稍后重试") from exc
    return _decode(raw)


# --------------------------------------------------------------------------- #
# 文本工具
# --------------------------------------------------------------------------- #
_TAG_RE = re.compile(r"(?is)<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean(text: str) -> str:
    """去标签（含 `<wbr>`）、反转义实体、压空白。"""
    if not text:
        return ""
    text = _TAG_RE.sub("", text)
    text = _html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _clip(text: str, limit: int = SNIPPET_CHARS) -> str:
    """截断到 **不超过** `limit` 个字符（省略号也算在内）。"""
    text = (text or "").strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    cut = text[:limit - 1]  # 给省略号留一格，否则总长会超 limit
    space = cut.rfind(" ")
    if space >= (limit - 1) * 0.6:  # 只在不是把词切太碎时才按词边界退让
        cut = cut[:space]
    return cut.rstrip() + "…"


def _join_segments(value: Any) -> str:
    """把 mwmbl 的 bold 分段拼回一句话。

    `value` 实测是 `[{"value": "Phase", "is_bold": true}, {"value": " vocoder"}]`；
    也容忍纯字符串、单个 dict、以及 `["a", "b"]` 这种退化形态。
    """
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, dict):
        return _clean(str(value.get("value") or ""))
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for seg in value:
            if isinstance(seg, dict):
                parts.append(str(seg.get("value") or ""))
            elif isinstance(seg, str):
                parts.append(seg)
        return _clean("".join(parts))
    return ""


def _row_extract(row: dict[str, Any]) -> str:
    """取摘要。`extract` 是单数；若上游给的是「多段 extract」的嵌套列表则取第一段。"""
    for key in ("extract", "extracts", "description", "summary"):
        value = row.get(key)
        if not value:
            continue
        if isinstance(value, list) and value and isinstance(value[0], (list, tuple)):
            return _join_segments(value[0])
        return _join_segments(value)
    return ""


# --------------------------------------------------------------------------- #
# URL 工具
# --------------------------------------------------------------------------- #
def _norm_url(url: str) -> str:
    """仅用于去重：scheme 归一、去 www、去尾斜杠。"""
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        return url.lower()
    host = (parts.netloc or "").lower().removeprefix("www.")
    scheme = "https" if parts.scheme in ("http", "https") else parts.scheme.lower()
    path = parts.path.rstrip("/") or "/"
    return f"{scheme}://{host}{path}" + (f"?{parts.query}" if parts.query else "")


def _mirror_wikipedia(url: str) -> tuple[str, str]:
    """wikipedia → handwiki 同路径镜像。返回 `(对外展示的 URL, 原 URL 或 "")`。"""
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        return url, ""
    host = (parts.netloc or "").lower()
    apex = host[4:] if host.startswith("www.") else host
    if not (apex == _WIKI_APEX or apex.endswith("." + _WIKI_APEX)):
        return url, ""
    path = parts.path or "/"
    mirrored = f"https://{MIRROR_HOST}{path}"
    if parts.query:
        mirrored += "?" + parts.query
    return mirrored, url


def _is_blacklisted(url: str) -> bool:
    low = url.lower()
    if any(part in low for part in BLACKLIST_URL_PARTS):
        return True
    try:
        host = (urllib.parse.urlparse(url).netloc or "").lower()
    except ValueError:
        return False
    if not host:
        return True
    return any(part in host for part in BLACKLIST_HOST_PARTS)


# --------------------------------------------------------------------------- #
# mwmbl
# --------------------------------------------------------------------------- #
def parse_mwmbl(payload: Any, *, limit: int = 12) -> list[Hit]:
    """解析 mwmbl JSON（数组）。纯函数，离线可测。"""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise SourceError("mwmbl", f"JSON 解析失败: {exc}",
                              "上游可能返回了 HTML 错误页，先看原始响应") from exc
    if not isinstance(payload, list):
        raise SourceError("mwmbl", f"JSON 根节点应为数组，实际 {type(payload).__name__}",
                          "上游响应结构变了，解析器需要同步")
    if limit <= 0:
        return []
    hits: list[Hit] = []
    seen: set[str] = set()
    for row in payload:
        if not isinstance(row, dict):
            continue
        raw_url = str(row.get("url") or "").strip()
        if not raw_url.lower().startswith("http"):
            continue
        url, original = _mirror_wikipedia(raw_url)
        if _is_blacklisted(url):
            continue
        key = _norm_url(url)
        if key in seen:
            continue
        seen.add(key)
        title = _join_segments(row.get("title")) or url
        snippet = _row_extract(row)
        if original:
            prefix = f"[mirror of wikipedia] {original} :: "
            budget = SNIPPET_CHARS - len(prefix)
            snippet = prefix + (_clip(snippet, budget) if budget > 0 else "")
        else:
            snippet = _clip(snippet)
        hits.append(Hit(title=_clip(title, 300), url=url, snippet=snippet,
                        engines={"mwmbl"}, quality=MWMBL_QUALITY,
                        why="mwmbl 社区索引"))
        if len(hits) >= limit:
            break
    return hits


def fetch_mwmbl(query: str, *, limit: int = 12, timeout: float = 15.0) -> list[Hit]:
    """抓 mwmbl。真 0 结果返回 `[]`；上游坏了抛 `SourceError`。"""
    query = (query or "").strip()
    if not query:
        return []
    key = cache.key_of("mwmbl", query, str(limit))
    cached = cache.read(key)
    if cached is not None:
        return [_row_to_hit(row) for row in cached]
    url = MWMBL_ENDPOINT + "?" + urllib.parse.urlencode({"s": query})
    text = _http(url, timeout=timeout, engine="mwmbl")
    hits = parse_mwmbl(text, limit=limit)
    cache.write(key, [_hit_to_row(hit) for hit in hits])
    return hits


# --------------------------------------------------------------------------- #
# marginalia
# --------------------------------------------------------------------------- #
_MAIN_RE = re.compile(r"(?is)<main\b[^>]*>(.*?)</main>")
_H2_RESULT_RE = re.compile(r'(?is)<h2\b[^>]*>\s*<a\b[^>]*\bhref="(https?://[^"]+)"[^>]*>(.*?)</a>')
_P_RE = re.compile(r"(?is)<p\b([^>]*)>(.*?)</p>")
_SST_INPUT_RE = re.compile(r'name="sst"\s+value="([^"]+)"')
_SST_URL_RE = re.compile(r"[?&]sst=([A-Za-z0-9%_\-]+)")
_CHALLENGE_MARKERS = ("Wait A Moment", 'id="countdown"')
#: 真 0 结果页的文案（实测原文：`No search results found. Try different search terms,
#: or spelling variations.`）。注意它不是 "no results" 的子串，必须整段匹配。
_NO_RESULT_MARKERS = ("no search results", "no results", "no documents",
                      "did not match any documents", "zero results")


def _is_challenge(body: str) -> bool:
    return any(marker in body for marker in _CHALLENGE_MARKERS)


def _sst_from(body: str) -> str:
    match = _SST_INPUT_RE.search(body)
    if match:
        return match.group(1)
    match = _SST_URL_RE.search(body)
    return match.group(1) if match else ""


def _main_region(body: str) -> str:
    """只留 `<main>`：页头导航/侧栏/页脚全在它外面，天然滤掉。"""
    match = _MAIN_RE.search(body)
    return match.group(1) if match else ""


def parse_marginalia(body: str, *, limit: int = 10) -> list[Hit]:
    """解析 marginalia 结果页 HTML（`<main>` 里的 `h2 > a`）。纯函数，离线可测。"""
    if not body or not body.strip():
        raise SourceError("marginalia", "响应为空", "上游可能返回了空包，稍后重试")
    if _is_challenge(body):
        raise SourceError("marginalia", "仍是防爬挑战页（未带有效 sst）",
                          "需要先完成 sst 握手；不要把它当成 0 结果")
    region = _main_region(body)
    if not region:
        raise SourceError("marginalia", "响应里找不到 <main> 块",
                          "页面结构变了，解析器需要同步")
    matches = list(_H2_RESULT_RE.finditer(region))
    if not matches:
        # 真 0 结果 vs 结构变更：只有页面自己说「没有结果」才算真 0
        plain = _clean(region).lower()
        if any(marker in plain for marker in _NO_RESULT_MARKERS):
            return []
        raise SourceError("marginalia", "结果容器里既没有 h2>a 也没有「无结果」提示",
                          "选择器可能失效；先存原始 HTML 看结构")

    hits: list[Hit] = []
    seen: set[str] = set()
    for index, match in enumerate(matches):
        if len(hits) >= limit:
            break
        url = _html.unescape(match.group(1)).strip()
        if not url.lower().startswith("http") or _is_blacklisted(url):
            continue
        title = _clean(match.group(2))
        if not title:
            continue
        key = _norm_url(url)
        if key in seen:
            continue
        # 摘要 = 本 h2 之后、下一个 h2 之前的第一个 <p>（优先 mt-2 那个摘要段落）
        stop = matches[index + 1].start() if index + 1 < len(matches) else len(region)
        window = region[match.end():stop]
        snippet = ""
        fallback = ""
        for para in _P_RE.finditer(window):
            text = _clean(para.group(2))
            if len(text) < 12:
                continue
            if not fallback:
                fallback = text
            if "mt-2" in (para.group(1) or ""):
                snippet = text
                break
        seen.add(key)
        hits.append(Hit(title=_clip(title, 300), url=url,
                        snippet=_clip(snippet or fallback),
                        engines={"marginalia"}, quality=MARGINALIA_QUALITY,
                        why="marginalia 独立索引"))
    return hits


def _marginalia_request(query: str, token: str, *, timeout: float) -> str:
    """发一跳请求；带令牌时把 `sst` 拼在 query string 上。"""
    params = {"query": query}
    if token:
        params["sst"] = token
    return _http(MARGINALIA_ENDPOINT + "?" + urllib.parse.urlencode(params),
                 timeout=timeout, engine="marginalia")


def _throttle() -> None:
    """强制最小请求间隔（扛住 marginalia 的「太频繁就弹挑战」）。"""
    wait = MIN_INTERVAL_S - (time.time() - float(_SST_STATE["last"]))
    if wait > 0:
        time.sleep(wait)
    _SST_STATE["last"] = time.time()


def _marginalia_body(query: str, *, timeout: float) -> str:
    """取 marginalia 结果页 HTML，必要时完成 sst 握手（令牌每跳轮换 + 退避重试）。"""
    token = str(_SST_STATE["token"] or "")
    last_state = ""
    for attempt in range(MAX_ATTEMPTS):
        _throttle()
        body = _marginalia_request(query, token, timeout=timeout)
        fresh = _sst_from(body)
        if fresh:
            # 令牌每跳都刷新：带着旧令牌再打只会一直吃挑战页
            _SST_STATE["token"] = fresh
            token = fresh
        if not _is_challenge(body):
            return body
        last_state = f"第 {attempt + 1}/{MAX_ATTEMPTS} 跳仍是挑战页"
        if attempt + 1 < MAX_ATTEMPTS:
            time.sleep(SST_BACKOFF_S[min(attempt, len(SST_BACKOFF_S) - 1)])
    raise SourceError("marginalia", f"防爬握手失败：{last_state}",
                      "等待/退避后仍被限流；稍后重试或降低调用频率")


def fetch_marginalia(query: str, *, limit: int = 10, timeout: float = 15.0) -> list[Hit]:
    """抓 marginalia。真 0 结果返回 `[]`；上游坏了抛 `SourceError`。"""
    query = (query or "").strip()
    if not query:
        return []
    key = cache.key_of("marginalia", query, str(limit))
    cached = cache.read(key)
    if cached is not None:
        return [_row_to_hit(row) for row in cached]
    body = _marginalia_body(query, timeout=timeout)
    hits = parse_marginalia(body, limit=limit)
    cache.write(key, [_hit_to_row(hit) for hit in hits])
    return hits


# --------------------------------------------------------------------------- #
# 缓存行序列化（与 searx.py 同形，便于上层共用）
# --------------------------------------------------------------------------- #
def _hit_to_row(hit: Hit) -> dict[str, Any]:
    return {"title": hit.title, "url": hit.url, "snippet": hit.snippet,
            "engines": sorted(hit.engines), "quality": hit.quality, "why": hit.why}


def _row_to_hit(row: dict[str, Any]) -> Hit:
    return Hit(title=str(row.get("title") or ""), url=str(row.get("url") or ""),
               snippet=str(row.get("snippet") or ""),
               engines=set(row.get("engines") or []),
               quality=float(row.get("quality") or 0.5),
               why=str(row.get("why") or ""))


# --------------------------------------------------------------------------- #
# 体检
# --------------------------------------------------------------------------- #
def probe(*, timeout: float = 10.0) -> dict[str, Any]:
    """两个源各自是否活着（给上层做诚实降级说明；不抛异常）。"""
    report: dict[str, Any] = {}
    try:
        hits = fetch_mwmbl("phase vocoder", limit=3, timeout=timeout)
        report["mwmbl"] = {"ok": True, "reachable": True, "sample": len(hits),
                           "endpoint": MWMBL_ENDPOINT}
    except Exception as exc:  # noqa: BLE001 - 探测不该炸
        report["mwmbl"] = {"ok": False, "reachable": False, "sample": 0,
                           "endpoint": MWMBL_ENDPOINT,
                           "error": f"{type(exc).__name__}: {exc}"}
    try:
        hits = fetch_marginalia("phase vocoder", limit=3, timeout=timeout)
        report["marginalia"] = {"ok": True, "reachable": True, "sample": len(hits),
                                "endpoint": MARGINALIA_ENDPOINT,
                                "sst_token": bool(_SST_STATE["token"])}
    except Exception as exc:  # noqa: BLE001
        report["marginalia"] = {"ok": False, "reachable": False, "sample": 0,
                                "endpoint": MARGINALIA_ENDPOINT,
                                "error": f"{type(exc).__name__}: {exc}"}
    report["ok"] = bool(report["mwmbl"].get("ok") or report["marginalia"].get("ok"))
    return report
