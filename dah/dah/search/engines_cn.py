"""中文网页搜索引擎抓取层：搜狗移动版（sogou-mobile）+ 中国搜索（chinaso）。

## 为什么要单独一层

`searx.py` 走本机 SearXNG，而本机 SearXNG 只接了 Bing；Bing 对中文/技术查询的回
서语义相关性很差（详见 `docs/BENCH.md`）。这一层直接抓中文引擎的 HTML/JSON，给
`dah/search/` 补一路**真正的中文召回**。

## 2026-11-22 本机实测（别重复踩）

已经死掉、**不要再试**的：

- `www.baidu.com` / `m.baidu.com` / `xueshu.baidu.com` → 2649B 的「百度安全验证」页，
  等 20s 不解封。
- `www.sogou.com/web`（桌面版）→ 3811B 封禁页。
- `www.so.com` → CAPTCHA。
- Bing（www / cn / global，任何参数组合：`ensearch` / `mkt` / `setlang` /
  `format=rss` / cookie）→ 语义无关垃圾结果：`zstandard frame format spec` 回
  智慧树网 / online-dice.com，`webassembly tail call proposal` 回成人短剧站。

能用的（本模块实现）：

1. **搜狗移动版**：`https://wap.sogou.com/web/searchList.jsp?keyword=<quote>`。
   - 关键坑：`m.sogou.com` 同一个后端，但**现在会被判成爬虫**，返回
     5596B 的 `anticaptcha` 验证码页（`verify.css` + `atitle=搜狗搜索`）；而
     `wap.sogou.com` 同参数返回 238~275KB 的真实结果页，**不触发验证码**。
     所以先打 wap，失败再退回 m（m 现在基本必被拦，但换个网络环境可能反过来）。
   - 页面结构（实测）：每个结果卡片末尾有一个
     `<script id="data-<uuid>" type="application/json">{...}</script>`，
     里面的 JSON 有 `url`（**真实目标地址**）、`title`、`content`（带 `<em>` 高亮
     的摘要）、`showSiteAndDate`。这是最干净的来源。
   - 首选来源不是它：`<a href="./id=.../sec=...?url=<encode 后的真实地址>
     &pcurl=...&title=...">` 跳转链接的 `url=` 参数同样带真实地址，且**每条结果
     都有**（JSON 卡片只覆盖 8/10 条的富卡片，纯文字卡片没有 JSON）。
     所以解析顺序是：anchor `url=` 参数定位结果 → 同卡片区间内的 JSON 补
     title/snippet，取不到就退回 anchor 的 `title=` 参数与区间可见文本。

2. **中国搜索 chinaso**：**接口通了，但仍然不可用，只做可达性探测**。
   - 页面 `https://www.chinaso.com/newssearch/search?q=` 是 Vue 外壳（67KB，
     `<div id="app"></div>` 空壳），直接抓没有任何结果。
   - 真接口找到了：它的 webpack bundle（`/newssearch/js/app.7e0625c2.js`）里
     `h="//www.chinaso.com"`、`d="".concat(h,"/v5")`、`b="/general/v1/web"`，
     拼出来是 `https://www.chinaso.com/v5/general/v1/web/search`。
   - 还必须先访问一次搜索页拿 `uid` cookie，否则回
     `{"status":2,"msg":"ip control","data":{}}`。参数名确认 `q` 正确
     （换 `keyword`/`query`/`word`/`w`/`searchValue` 回
     `{"status":1,"msg":"empty param"}`）。
   - 接口**真能出结果**：查 `测试` 拿到 15 条（`display_result_count=155965,
     total=300, loadMore=true`）。但两个硬伤：
     1. **它是新闻搜索**，技术查询 0 条：`zstandard 帧格式` → `empty result`；
        `相位声码器` / `rust borrow checker 原理` → `status=0` 但 `data.data` 为空。
     2. **条目 URL 是加密跳转 token**：
        `https://www.chinaso.com/link?url=koWOJ%2Bfw4Smj...&pos=0&wd=...`，
        不是真实目标地址；要拿真地址得逐条解跳转，且违反 `Hit.url` 必须真实的约定。
        所以 `_chinaso_rows()` 直接丢掉这类条目。
   - 结论：对技术查询**恒 0 条可用结果**，`fetch_chinaso()` 按约定抛
     `RuntimeError` 说明原因（绝不静默返回 `[]`），`probe()` 如实报告接口状态
     （可达 / 出几条 / 为什么不可用）。

## 约定

- 每个 `Hit.engines` 是 `{"sogou-mobile"}` / `{"chinaso"}`。
- `url` 一定是 `http` 开头的真实目标地址，**不留搜索引擎跳转地址**（有测试卡这条）。
- `snippet` 去标签、压空白、≤200 字。
- 被封 / 验证码 / 结构不匹配 → `RuntimeError` 带明确原因；确认是「真没结果」的
  页面（页面里有「没有找到」类文案）才返回 `[]`。上层要靠这个区分「没结果」和
  「被封」。
- 纯标准库：`urllib` / `json` / `re` / `html`。
"""

from __future__ import annotations

import html as html_lib
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import cache
from .hit import Hit

#: 搜狗移动版 UA。桌面版 UA 会被判爬虫（3811B 封禁页），移动版 UA 才是正路。
SOGOU_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

#: 结果页地址。**顺序有意义**：wap 先（实测不触发反爬），m 后（换环境可能反过来）。
SOGOU_ENDPOINTS = (
    "https://wap.sogou.com/web/searchList.jsp",
    "https://m.sogou.com/web/searchList.jsp",
)

#: chinaso 真接口（从 app.js 的 webpack 常量还原：`//www.chinaso.com` + `/v5`
#: + `/general/v1/web` + `/search`）。实测被 ip control / empty result 挡住。
CHINASO_SHELL = "https://www.chinaso.com/newssearch/search"
CHINASO_API = "https://www.chinaso.com/v5/general/v1/web/search"

CHINASO_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

#: 少于这个字节数的「结果页」基本是拦截页/空壳（实测验证码页 5596B，
#: 真结果页 238~275KB）。留足余量，别把正常的小结果页误杀。
_MIN_RESULT_BYTES = 20000

#: 反爬 / 验证码特征。
_BLOCK_MARKERS = ("anticaptcha", "百度安全验证", "验证码", "captcha", "安全验证")

#: 「确实没有结果」的文案。命中这些才允许返回空列表。
_EMPTY_MARKERS = ("没有找到", "未找到相关", "暂无相关", "沒有找到", "no results found")

#: 结果跳转链接里的真实地址参数（按优先级）。
_URL_PARAMS = ("url", "pcurl", "pc_url", "link_url")

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[\s\u3000]+")
#: 卡片级 hydration JSON：`<script id="data-*" type="application/json">{...}</script>`
_JSON_SCRIPT_RE = re.compile(
    r'<script\b[^>]*type="application/json"[^>]*>(.*?)</script>', re.S | re.I)
_ANCHOR_RE = re.compile(r'<a\b[^>]*?href="([^"]*)"', re.I)
_EMPTY_INNER_RE = re.compile(r"<(%s)\b[^>]*>(.*?)</\1\s*>" % "script|style", re.S | re.I)


# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #
def _text(fragment: str, limit: int = 200) -> str:
    """去标签、反转义、压空白，截断到 `limit` 字（`snippet` 只用这个）。"""
    if not fragment:
        return ""
    plain = html_lib.unescape(_TAG_RE.sub(" ", fragment))
    return _WS_RE.sub(" ", plain).strip()[:limit]


def _mask_nested(markup: str) -> str:
    """把 `<script>` / `<style>` 的**内容**替换成等长空格（保留外标签）。

    保留长度是为了让偏移量还能和原文对齐：JSON 卡片要从原文取（里面有数据），
    anchor 要从「挖空脚本后」的文本取（避免把脚本里的字符串当链接）。两者
    位置可比，结果顺序才不会乱。
    """
    return _EMPTY_INNER_RE.sub(
        lambda m: m.group(0)[: m.start(2) - m.start(0)] + " " * len(m.group(2))
        + m.group(0)[m.end(2) - m.start(0):], markup)


def _url_key(url: str) -> str:
    """去重用的规范化 key：忽略 scheme、www、末尾斜杠、fragment。"""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()
    host = (parsed.netloc or "").lower().removeprefix("www.")
    path = (parsed.path or "/").rstrip("/") or "/"
    return f"{host}{path}?{parsed.query}" if parsed.query else f"{host}{path}"


def _is_engine_url(url: str) -> bool:
    """是不是搜索引擎自己的跳转地址（这种 URL 不能交出去）。"""
    host = urllib.parse.urlsplit(url).netloc.lower()
    return "sogou.com" in host or "chinaso.com" in host or host.endswith("sogoucdn.com")


def _unquote_url(value: str) -> str:
    """跳转参数可能被 encode 过（`https%3A%2F%2F...`），还原成裸地址。

    注意不能只判 `startswith("http")`：`https%3A%2F%2F...` 也以 `http` 开头，
    那样会把编码串当裸地址交出去（有测试卡这条）。
    """
    cand = value.strip()
    if cand.startswith(("http://", "https://")):
        return cand
    cand = urllib.parse.unquote(cand)
    return cand if cand.startswith(("http://", "https://")) else ""


def _http_get(url: str, *, timeout: float, ua: str,
              opener: urllib.request.OpenerDirector | None = None,
              referer: str = "", accept: str = "text/html,application/xhtml+xml,*/*;q=0.8",
              ) -> tuple[int, str]:
    """发一个 GET，返回 `(status, text)`；HTTP 错误也返回状态码而不是直接抛。"""
    headers = {"User-Agent": ua, "Accept": accept,
               "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if referer:
        headers["Referer"] = referer
    request = urllib.request.Request(url, headers=headers)
    try:
        opener = opener or urllib.request.build_opener()
        with opener.open(request, timeout=timeout) as resp:  # noqa: S310 - 固定目标站
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.status, raw.decode(charset, "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        return exc.code, raw.decode("utf-8", "replace")


def _rows_to_hits(rows: list[dict[str, Any]], engine: str) -> list[Hit]:
    return [Hit(title=str(r.get("title") or ""), url=str(r.get("url") or ""),
                snippet=str(r.get("snippet") or ""), engines={engine},
                quality=float(r.get("quality") or 0.5))
            for r in rows if str(r.get("url") or "").startswith("http")]


def _hits_to_rows(hits: list[Hit]) -> list[dict[str, Any]]:
    return [{"title": h.title, "url": h.url, "snippet": h.snippet,
             "quality": h.quality} for h in hits]


# --------------------------------------------------------------------------- #
# 搜狗移动版：页面判定
# --------------------------------------------------------------------------- #
def _block_reason(markup: str, size: int) -> str:
    """返回拦截原因（空串表示看起来是正常结果页）。"""
    lowered = markup.lower()
    for marker in _BLOCK_MARKERS:
        if marker.lower() in lowered:
            return f"block page (captcha marker {marker!r}, {size}B)"
    if size < _MIN_RESULT_BYTES:
        return f"block page (suspiciously small, {size}B)"
    return ""


def _looks_empty(markup: str) -> bool:
    """页面明确说「没找到」。只有这种情况才允许返回空列表。"""
    lowered = markup.lower()
    return any(m.lower() in lowered for m in _EMPTY_MARKERS)


# --------------------------------------------------------------------------- #
# 搜狗移动版：解析
# --------------------------------------------------------------------------- #
def _json_cards(markup: str) -> list[tuple[int, dict[str, Any]]]:
    """抽卡片级 hydration JSON：`<script type="application/json">`。

    只保留带 `shouldShowTime`（结果卡片标记）+ `url` + `title` 的对象；
    同页还有 `webx-data-global`（gVar/gConf/hotWords）等全局 JSON，不能混进来。
    """
    cards: list[tuple[int, dict[str, Any]]] = []
    for match in _JSON_SCRIPT_RE.finditer(markup):
        blob = match.group(1).strip()
        if not blob.startswith("{"):
            continue
        try:
            obj = json.loads(blob)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "shouldShowTime" not in obj:
            continue
        if not str(obj.get("url") or "").startswith("http"):
            continue
        if not str(obj.get("title") or "").strip():
            continue
        cards.append((match.start(), obj))
    return cards


def _anchor_links(masked: str) -> list[tuple[int, str, str]]:
    """抽结果跳转链接：`<a href="...?url=<真实地址>&...&title=...">`。

    返回 `(位置, 真实 URL, title 参数原文)`，保持文档顺序。
    """
    links: list[tuple[int, str, str]] = []
    for match in _ANCHOR_RE.finditer(masked):
        href = html_lib.unescape(match.group(1))
        if "?" not in href:
            continue
        query = href.split("?", 1)[1]
        try:
            params = urllib.parse.parse_qs(query, keep_blank_values=True)
        except ValueError:
            continue
        url = ""
        for name in _URL_PARAMS:
            for value in params.get(name) or []:
                url = _unquote_url(value)
                if url:
                    break
            if url:
                break
        if not url or _is_engine_url(url):
            continue
        links.append((match.start(), url, (params.get("title") or [""])[0]))
    return links


def _visible_text(masked: str, start: int, end: int, limit: int = 200) -> str:
    """取一段区间的可见文本（脚本已挖空，标签会被 `_text` 去掉）。"""
    return _text(masked[start:end], limit)


def parse_sogou_html(markup: str) -> list[Hit]:
    """把搜狗移动版结果页解析成 `Hit` 列表（纯函数，测试直接喂 fixture）。

    解析顺序：anchor `url=` 参数（每条结果都有）→ 同卡片区间内的 JSON 卡片补
    `title`/`content` → 兜底用 anchor 的 `title=` 参数与区间可见文本。
    """
    if not markup:
        return []
    masked = _mask_nested(markup)
    cards = _json_cards(markup)
    links = _anchor_links(masked)

    # 1) 按 URL 去重（同一卡片常有多个 anchor：图片、标题各一个）
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pos, url, title_param in links:
        key = _url_key(url)
        if key in seen:
            continue
        seen.add(key)
        entries.append({"pos": pos, "url": url, "title_param": title_param})

    # 2) 卡片区间：从本结果的第一个 anchor 到下一条不同结果的 anchor。
    #    这一段里若有 JSON 卡片，就是本结果的富数据。
    for index, entry in enumerate(entries):
        end = entries[index + 1]["pos"] if index + 1 < len(entries) else len(masked)
        card: dict[str, Any] | None = None
        for card_pos, obj in cards:
            if entry["pos"] <= card_pos < end:
                card = obj
                break
        title = _text(str(card.get("title") or "")) if card else ""
        if not title:
            title = _text(entry["title_param"])
        snippet = ""
        if card:
            snippet = _text(str(card.get("content") or ""))
            card_url = str(card.get("url") or "")
            if card_url.startswith("http") and not _is_engine_url(card_url):
                entry["url"] = card_url
        if not snippet:
            snippet = _visible_text(masked, entry["pos"], end)
        entry["title"] = title
        entry["snippet"] = snippet

    # 3) 没有对应 anchor 的卡片（极少见）：按位置补进来，别丢结果。
    anchors_keys = {_url_key(e["url"]) for e in entries}
    for card_pos, obj in cards:
        url = str(obj.get("url") or "")
        key = _url_key(url)
        if key in anchors_keys or _is_engine_url(url):
            continue
        anchors_keys.add(key)
        entries.append({
            "pos": card_pos, "url": url,
            "title": _text(str(obj.get("title") or "")),
            "snippet": _text(str(obj.get("content") or "")),
        })

    entries.sort(key=lambda item: item["pos"])

    hits: list[Hit] = []
    emitted: set[str] = set()
    for entry in entries:
        url = str(entry.get("url") or "")
        title = str(entry.get("title") or "").strip()
        if not url.startswith("http") or _is_engine_url(url) or not title:
            continue
        key = _url_key(url)
        if key in emitted:
            continue
        emitted.add(key)
        hits.append(Hit(title=title, url=url,
                        snippet=str(entry.get("snippet") or ""),
                        engines={"sogou-mobile"}))
    return hits


# --------------------------------------------------------------------------- #
# 搜狗移动版：抓取
# --------------------------------------------------------------------------- #
def fetch_sogou_mobile(query: str, *, limit: int = 10,
                        timeout: float = 12.0) -> list[Hit]:
    """抓搜狗移动版一路结果（带 TTL 缓存）。

    先打 `wap.sogou.com`（实测不触发反爬），失败再退 `m.sogou.com`。
    被封 / 结构不匹配 → `RuntimeError`（**不静默返回空**）；页面明确说没找到 → `[]`。
    """
    query = (query or "").strip()
    if not query:
        return []
    key = cache.key_of("sogou-mobile", query, str(limit))
    cached = cache.read(key)
    if cached is not None:
        return _rows_to_hits(cached, "sogou-mobile")[:limit]

    errors: list[str] = []
    for endpoint in SOGOU_ENDPOINTS:
        url = f"{endpoint}?keyword={urllib.parse.quote(query)}"
        try:
            status, markup = _http_get(url, timeout=timeout, ua=SOGOU_UA)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"{urllib.parse.urlsplit(endpoint).netloc}: {type(exc).__name__}: {exc}")
            continue
        size = len(markup.encode("utf-8", "replace"))
        host = urllib.parse.urlsplit(endpoint).netloc
        if status != 200:
            errors.append(f"{host}: HTTP {status}")
            continue
        if _looks_empty(markup):
            # 页面自己说「没找到」——哪怕页面很小，这也是**真没结果**，不是被封。
            # 所以这句必须排在体积启发式前面，否则小号空结果页会被误判成拦截页。
            return []
        reason = _block_reason(markup, size)
        if reason:
            errors.append(f"{host}: {reason}")
            if "captcha" in reason:
                # 验证码是**按 IP 记账**的，换端点没用（实测 m/wap 同时被拦），
                # 再打一次只是白烧配额、拖慢失败。直接报错，让调用方退避重试。
                break
            continue
        hits = parse_sogou_html(markup)
        if not hits:
            errors.append(f"{host}: structure mismatch (no result blocks in {size}B)")
            continue
        hits = hits[:limit]
        cache.write(key, _hits_to_rows(hits))
        return hits

    raise RuntimeError(
        "sogou-mobile: " + "; ".join(errors or ["no endpoint tried"])
        + " | 提示：搜狗按 IP 限流，实测冷却约 75s 后 wap 端点恢复"
          "（2026-11-22：连续请求后 m.wap 同时回 5.6KB 验证码页，等 75s 再打 wap "
          "返回 245KB/10 条）；请退避重试，不要连续重打")


# --------------------------------------------------------------------------- #
# 中国搜索：只有 probe（接口被服务端挡）
# --------------------------------------------------------------------------- #
def _chinaso_session(timeout: float) -> tuple[urllib.request.OpenerDirector, list[tuple[str, str]]]:
    """先访问一次搜索页拿 `uid` cookie（不带 cookie 打接口会回 `ip control`）。"""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    cookie_pairs: list[tuple[str, str]] = []
    try:
        _http_get(f"{CHINASO_SHELL}?q={urllib.parse.quote('测试')}",
                  timeout=timeout, ua=CHINASO_UA, opener=opener)
    except (urllib.error.URLError, TimeoutError, OSError):
        return opener, cookie_pairs
    for cookie in jar:
        cookie_pairs.append((cookie.name, cookie.value or ""))
    return opener, cookie_pairs


def _chinaso_rows(payload: Any) -> list[dict[str, str]]:
    """从 chinaso 响应里抠结果行。

    实测响应形态（`data` 是 dict）：

    ```
    {"display_result_count":155965,"total":300,"loadMore":true,"nextIndex":15,
     "data":[{"title":"…<em>测试</em>…","url":"https://www.chinaso.com/link?url=<加密>",
              "snippet":"…","source":"环球财经网","timestamp":1795234489}, …]}
    ```

    注意结果在 `data.data`（不是 `data`），所以 `data/list/result/items/docs` 都试。

    **主动丢掉 `chinaso.com/link?url=` 这类跳转地址**：它的 `url` 参数是加密 token
    （`koWOJ%2Bfw4SmjW47R9tQkLLVyZo0sT%2F...`），不是真实目标地址；`Hit.url` 的
    约定是「真实 http 目标」，把跳转地址交出去会污染上层去重与排序。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    buckets: list[list[Any]] = []
    if isinstance(data, list):
        buckets.append(data)
    elif isinstance(data, dict):
        for name in ("data", "result", "results", "list", "items", "docs"):
            value = data.get(name)
            if isinstance(value, list):
                buckets.append(value)
    rows: list[dict[str, str]] = []
    for bucket in buckets:
        for row in bucket:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or row.get("link") or row.get("pcUrl") or "")
            title = str(row.get("title") or row.get("name") or "")
            snippet = str(row.get("content") or row.get("snippet")
                          or row.get("summary") or row.get("abstract") or "")
            if not url.startswith(("http://", "https://")) or not title.strip():
                continue
            if _is_engine_url(url):
                continue
            rows.append({"title": _text(title), "url": url, "snippet": _text(snippet)})
    return rows


def _chinaso_item_count(payload: Any) -> int:
    """原始条目数（含被丢掉的跳转地址条目），用于把「接口通了但没结果」说清楚。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        return len(data["data"])
    if isinstance(data, list):
        return len(data)
    return 0


def fetch_chinaso(query: str, *, limit: int = 10, timeout: float = 12.0) -> list[Hit]:
    """中国搜索：**当前不可用，恒抛 `RuntimeError`**（诚实降级，不返回 `[]`）。

    ## 2026-11-22 实测：接口通了，但两个硬伤让它出不了可用的 `Hit`

    真接口是 **`https://www.chinaso.com/v5/general/v1/web/search`**，从
    `/newssearch/js/app.7e0625c2.js` 的 webpack 常量还原出来
    （`h="//www.chinaso.com"`、`d="".concat(h,"/v5")`、`b="/general/v1/web"`）。
    页面本身是 Vue 外壳（67KB），直接抓没有结果，必须走这个 API。

    参数名已确认：`q` 才是搜索词（换 `keyword`/`query`/`word`/`w`/`searchValue`
    会回 `{"status":1,"msg":"empty param"}`）。还必须先访问一次搜索页拿到 `uid`
    cookie，否则回 `{"status":2,"msg":"ip control"}`。

    接口**确实能返回结果**——查 `测试` 拿到 15 条，响应里
    `display_result_count=155965, total=300, loadMore=true`。但是：

    1. **它是新闻搜索，技术查询直接 0 条**。`zstandard 帧格式` → `empty result`；
       `相位声码器` / `相位声码器 phasiness 消除` / `rust borrow checker 原理` →
       `status=0` 但 `data.data` 为空。只有「测试」这类通用中文词才有结果，
       拿它做技术检索召回等于 0。
    2. **结果 URL 是加密跳转 token，不是真实地址**：条目的 `url` 形如
       `https://www.chinaso.com/link?url=koWOJ%2Bfw4SmjW47R9tQkLLVyZo0sT%2Fqm9hvrVCKJsM6l8MbwFteTcM6RKwfR98c2&pos=0&wd=%E6%B5%8B%E8%AF%95`。
       要拿到真实目标得逐条再发一次请求解跳转，而且它违反 `Hit.url`「必须是真实
       http 目标」的约定（也会污染上层去重），所以 `_chinaso_rows()` 主动丢掉这些条目。

    两条加起来的结果：**对技术查询恒 0 条**，因此这里按约定抛 `RuntimeError`
    并带服务端原话，绝不静默返回 `[]`。若将来它的索引覆盖技术内容、或者改成给
    真实 URL，`_chinaso_rows()` 会自动把带 `url`+`title` 的行接上来（有测试覆盖）。

    上层要中文召回请用 `fetch_sogou_mobile()`；`probe()` 会如实报告 chinaso 的
    接口状态（可达 / 能出结果 / 但跳转地址不可用）。
    """
    query = (query or "").strip()
    if not query:
        return []
    key = cache.key_of("chinaso", query, str(limit))
    cached = cache.read(key)
    if cached is not None:
        return _rows_to_hits(cached, "chinaso")[:limit]

    opener, cookies = _chinaso_session(timeout)
    url = f"{CHINASO_API}?{urllib.parse.urlencode({'q': query, 'page': 1, 'size': limit})}"
    try:
        status, body = _http_get(
            url, timeout=timeout, ua=CHINASO_UA, opener=opener,
            referer=f"{CHINASO_SHELL}?q={urllib.parse.quote(query)}",
            accept="application/json, text/plain, */*")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"chinaso: network error: {type(exc).__name__}: {exc}") from exc

    try:
        payload = json.loads(body)
    except ValueError:
        raise RuntimeError(
            f"chinaso: non-JSON response (HTTP {status}, {len(body)}B): "
            f"{body.strip()[:100]!r}") from None

    verdict = (f"status={payload.get('status')!r} msg={payload.get('msg')!r}"
               if isinstance(payload, dict) else f"unexpected payload {type(payload).__name__}")

    rows = _chinaso_rows(payload)
    if rows:
        hits = [Hit(title=row["title"], url=row["url"], snippet=row["snippet"],
                    engines={"chinaso"}) for row in rows[:limit]]
        cache.write(key, _hits_to_rows(hits))
        return hits

    raw_items = _chinaso_item_count(payload)
    if raw_items:
        raise RuntimeError(
            f"chinaso: {raw_items} raw items but all have jump URLs "
            f"(chinaso.com/link?url=<token>), not real targets ({verdict}); "
            f"refusing to emit redirect URLs - see engines_cn.fetch_chinaso docstring")
    raise RuntimeError(
        f"chinaso: no usable results ({verdict}); it is a NEWS index - technical "
        f"queries return 0 items, and its item URLs are encrypted jump tokens "
        f"(cookies sent: {len(cookies)}) - see engines_cn.fetch_chinaso docstring "
        f"(实测 2026-11-22)")


# --------------------------------------------------------------------------- #
# 可达性探测
# --------------------------------------------------------------------------- #
def probe(*, timeout: float = 8.0) -> dict[str, Any]:
    """两个引擎的可达性报告（给上层做诚实降级说明；**不抛异常**）。

    返回结构：

    ```
    {"ok": bool, "engines": {"sogou-mobile": {...}, "chinaso": {...}}, "usable": [...]}
    ```
    """
    report: dict[str, Any] = {"ok": False, "usable": [], "engines": {}}

    # --- sogou-mobile ---
    sogou: dict[str, Any] = {"engine": "sogou-mobile", "reachable": False,
                             "blocked": False, "results": 0}
    for endpoint in SOGOU_ENDPOINTS:
        host = urllib.parse.urlsplit(endpoint).netloc
        try:
            status, markup = _http_get(
                f"{endpoint}?keyword={urllib.parse.quote('测试')}", timeout=timeout, ua=SOGOU_UA)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            sogou.setdefault("errors", []).append(f"{host}: {type(exc).__name__}: {exc}")
            continue
        size = len(markup.encode("utf-8", "replace"))
        reason = _block_reason(markup, size) if status == 200 else f"HTTP {status}"
        if reason:
            sogou["blocked"] = True
            sogou.setdefault("errors", []).append(f"{host}: {reason}")
            continue
        hits = parse_sogou_html(markup)
        sogou.update({"reachable": True, "blocked": False, "endpoint": endpoint,
                      "host": host, "status": status, "bytes": size,
                      "results": len(hits)})
        if hits:
            report["usable"].append("sogou-mobile")
        break
    report["engines"]["sogou-mobile"] = sogou

    # --- chinaso ---
    chinaso: dict[str, Any] = {"engine": "chinaso", "reachable": False,
                               "api": CHINASO_API, "gated": True, "results": 0}
    try:
        status, markup = _http_get(f"{CHINASO_SHELL}?q={urllib.parse.quote('测试')}",
                                   timeout=timeout, ua=CHINASO_UA)
        chinaso.update({"reachable": status == 200, "shell_status": status,
                        "shell_bytes": len(markup.encode("utf-8", "replace"))})
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        chinaso["error"] = f"{type(exc).__name__}: {exc}"
    try:
        opener, cookies = _chinaso_session(timeout)
        api_url = f"{CHINASO_API}?{urllib.parse.urlencode({'q': '测试', 'page': 1, 'size': 10})}"
        status, body = _http_get(api_url, timeout=timeout, ua=CHINASO_UA, opener=opener,
                                 accept="application/json, text/plain, */*")
        chinaso.update({"api_status": status, "api_body": body.strip()[:160],
                        "cookies": len(cookies)})
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            chinaso["api_verdict"] = f"status={payload.get('status')!r} msg={payload.get('msg')!r}"
            chinaso["api_items"] = _chinaso_item_count(payload)
            rows = _chinaso_rows(payload)
            chinaso["api_usable_rows"] = len(rows)
            # 接口能出结果 ≠ 能给 Hit：chinaso 的条目是加密跳转地址，全部被丢掉。
            if rows:
                chinaso["gated"] = False
                report["usable"].append("chinaso")
            elif chinaso["api_items"]:
                chinaso["note"] = "items present but all URLs are chinaso jump tokens"
            else:
                chinaso["note"] = "API alive but returns 0 items for this query (news index)"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        chinaso["api_error"] = f"{type(exc).__name__}: {exc}"
    report["engines"]["chinaso"] = chinaso

    report["ok"] = bool(report["usable"])
    return report
