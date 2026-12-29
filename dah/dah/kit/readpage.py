"""dah/kit/readpage.py — 抗封锁 / 抗重定向 / 能提正文的页面抓取器（纯 stdlib）。

为什么需要它（2026-11-22 本机实测教训）：

- 旧抓取层用 `DAH/1.0` 做 UA、且不跟随 **meta refresh**，于是
  `pyworld.readthedocs.io/en/latest/` 只拿到「68 字符的重定向页」；换成真实浏览器请求头后
  同一 URL 是 `200 / 89233 字节`。→ 本模块用 :data:`BROWSER_HEADERS`（含 `Accept-Encoding: identity`，
  避免 stdlib 解压地雷）+ 手动跟随 301/302/303/307/308 **与 meta refresh**。
- 有些站点（Cloudflare、中文站）对非浏览器 UA 直接 403/验证码，必须**归因**而不是笼统报失败：
  :func:`classify` 给出 blocked-403 / blocked-captcha / rate-limited / blocked-network / not-found /
  spa-shell / server-error。
- 被墙站点（维基百科、web.archive.org 等 TCP/SSL 层就断）唯一出路是**服务端读取代理**：
  :func:`fetch_article` 在 `allow_proxy_fallback=True` 时按 :data:`PROXY_ENDPOINTS` 依次试代理，
  第一个「载荷真的合格」的胜出，并如实标 `used_proxy` / `proxy_provider`。
  **实测（2026-11-22 晚）**：whateverorigin 的 `/get?url=` 已改成返回它自己的落地页
  （11188 字节、200 OK，不再有 `contents` JSON）——只看状态码+字节数会假成功，所以
  :func:`_proxy_payload_problem` 会显式拦掉；allorigins/raw 能真取回被墙页面（实测拿到
  118668 字节的维基条目、6268 字符正文）但**时通时断**（1/5 左右），因此对首个代理做一次重试。
- 站点常用「200 + 一段『页面不存在』文案」回答死链（软 404）：:func:`classify` 会看标题判成
  `not-found`，否则「代理抓回了别的页」会被当成成功。
- 正文提取要**去噪 + 优先容器**，否则 readthedocs 的侧边栏导航会污染正文：
  :func:`extract_article` 走 `<article>/<main>/[role=main]/#content/.markdown-body/.rst-content/
  .mw-parser-output` 优先级，并按 class/id 剔除 comment/sidebar/nav/footer/breadcrumb/share/related 等块。

设计约束：

- **纯标准库**（urllib / html.parser / re / json / codecs）。刻意**不**接 lxml 软依赖：
  同一份代码在测试机与生产机行为一致，解析质量靠容器优先级 + 去噪规则保证，而不是靠第三方解析器。
- import 期零 I/O、零网络；所有网络动作都在函数内完成。
- 所有函数**不抛网络异常**：失败用 `status=None` + `info["error"]` / `class=blocked-network` 表达，
  让调用方自己决定要不要兜底（诚实失败优先于抛栈）。
- 只允许 http/https（`file://`、`ftp://` 直接拒绝，避免误把本地文件当网页）。

契约值（:func:`classify` 返回值）：

    ok / blocked-403 / blocked-captcha / rate-limited / blocked-network /
    not-found / spa-shell / server-error

额外诊断值 `redirect`：3xx 未被跟随（超过 `max_redirects`、缺 Location、或重定向环）。
它是**诊断补充**，不属于上面 8 个归因桶——内容同样不可用，但不该被误判成 `ok`。

关键词只在**可见文本**里匹配（只有 4xx/5xx 才额外扫原始 HTML）：MediaWiki 的 JS 里有
`captcha` 字样，扫整份 HTML 会把正常维基条目误判成 `blocked-captcha`（实测踩过）。

额外诊断值 `redirect`：3xx 未被跟随（超过 `max_redirects`、缺 Location、或重定向环）。
它是**诊断补充**，不属于上面 8 个归因桶——内容同样不可用，但不该被误判成 `ok`。

公开 API：

    BROWSER_HEADERS / ALTERNATE_HEADERS / MOBILE_HEADERS   # 三套请求头（换 UA 兜底用）
    STRATEGIES                            # 兜底策略标签（稳定短名）
    request_plan(url) -> [(标签, URL, 请求头)]   # 代价从低到高的抓取计划
    fetch_bytes(url, ...) -> (status, body, info)
    classify(status, body, headers) -> str
    extract_article(html, base_url="") -> dict
    fetch_article(url, ...) -> dict
    explain_failure(status=..., text=..., ...) -> (reason, next)  # 结构化失败原因 + 下一步
    looks_like_shell(text) -> bool
    visible_chars(text) -> int
    probe(timeout=10.0) -> dict
    absolute_url(url, base_url="") -> str    # 相对 URL 规范化（canonical/link 解析用）
"""

from __future__ import annotations

import codecs
import gzip
import html as html_lib
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser
from typing import Any, Iterable, Iterator

__all__ = [
    "ALTERNATE_HEADERS",
    "BROWSER_HEADERS",
    "CLASSES",
    "FAILURE_NEXT",
    "MAX_BYTES",
    "MIN_ARTICLE_CHARS",
    "MOBILE_HEADERS",
    "PROBE_URLS",
    "PROXY_ENDPOINT",
    "STRATEGIES",
    "absolute_url",
    "classify",
    "explain_failure",
    "extract_article",
    "fetch_article",
    "fetch_bytes",
    "looks_like_shell",
    "probe",
    "request_plan",
    "visible_chars",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
#: 浏览器请求头（修 403 / 重定向的关键）。`Accept-Encoding: identity` 是刻意的：
#: 让服务端不压缩，省掉 stdlib 解压/编码串联的坑；万一仍然压缩，:func:`_unzip` 会兜底。
BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    "Accept-Encoding": "identity",
    "Connection": "close",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}

#: 单次响应体上限（8MB，与 net 家族一致），超出截断并标记。
MAX_BYTES = 8 * 1024 * 1024

#: 备用桌面请求头：有些站按「Chrome 版本号」拦，换 Firefox 能过（WAF 规则常按 UA 前缀匹配）。
ALTERNATE_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}

#: 移动端请求头：不少中文站/新闻站对桌面版上登录墙，移动版直接放行。
MOBILE_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

#: 兜底策略标签（顺序即代价从低到高；`via` / `tried` 只认这些稳定短名）。
#:
#: 为什么只有三条（2026-11-29 实测，见 `data/audit_fetch.py --strategies`）：
#: - `ua-alt` 在 UA 敏感站上救回 3/3（w3.org 的 PDF、antares.com：Chrome UA 被 403，
#:   换 Firefox UA 立刻 200）；`mobile` 3/3 命中且与 `ua-alt` 完全重合（同样字节数）；
#: - 曾经设想的 `host-variant`（去/加 www）实测 0/3：对 docs.python.org 造出
#:   `www.docs.python.org` 反而被安全策略拒；`scheme-variant` 唯一"命中"只是
#:   http→https 跳转，不算真实救回。两条都删掉，避免白花时间。
STRATEGIES: tuple[str, ...] = ("direct", "ua-alt", "mobile")

#: 正文少于这个字符数就判定 `ok=False`（可能是 SPA / 壳页 / 登录墙）。
MIN_ARTICLE_CHARS = 200

#: 服务端读取代理候选：`(名字, 模板, 类型)`。
#: `{q}` = URL 编码后的目标，`{raw}` = 原样目标。实测结论见 `data/probe_readpage.py --proxies`：
#: allorigins/raw 能真取到被墙页面但**时通时断**；whateverorigin 的 `/get` 现在返回它自己的
#: 落地页（不再返回 JSON）；codetabs 基本是 522。所以是「按顺序试 + 校验载荷」而不是只押一个。
PROXY_ENDPOINTS: tuple[tuple[str, str, str], ...] = (
    ("allorigins", "https://api.allorigins.win/raw?url={q}", "raw"),
    ("whateverorigin", "http://www.whateverorigin.org/get?url={q}", "json"),
    ("codetabs", "https://api.codetabs.com/v1/proxy?quest={q}", "raw"),
)

#: 单次抓取最多试几个代理（每个都失败要花 timeout，别无限试）。
MAX_PROXY_HOPS = 3

#: 代理「拿自己的落地页冒充结果」的识别词（实测 whateverorigin 就是这样骗过字节数统计的）。
_PROXY_SELF_MARKERS = (
    "whatever origin",
    "allorigins",
    "cors proxy",
    "codetabs",
    "cors.lol",
    "corsfix",
)

#: `classify` 契约值集合（`redirect` 是额外诊断值，见模块文档）。
CLASSES = (
    "ok",
    "blocked-403",
    "blocked-captcha",
    "rate-limited",
    "blocked-network",
    "not-found",
    "spa-shell",
    "server-error",
    "redirect",
)

#: 内置探针（`probe()` 用；覆盖正常站、被墙站、403 站、跳转站）。
PROBE_URLS: tuple[str, ...] = (
    "https://pyworld.readthedocs.io/en/latest/",
    "https://handwiki.org/wiki/Phase_vocoder",
    "https://developer.mozilla.org/en-US/docs/Web/API/AudioContext",
    "https://en.wikipedia.org/wiki/Phase_vocoder",
    "https://www.soundonsound.com/techniques/phase-vocoder",
    "https://httpbin.org/redirect/2",
)

#: 跟随的重定向状态码（303 之后语义变 GET，我们本来就只发 GET）。
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

#: meta refresh 允许自动跟随的最大延迟（秒）；`content="300;url=..."` 那种自动刷新不能跟。
_META_MAX_DELAY = 5.0

#: meta refresh 单次抓取最多跟随次数（与 HTTP 跳转共用 `max_redirects` 预算）。
_META_MAX_HOPS = 2

#: meta refresh 只在这种「小壳页」上跟随，避免在正常长页面上误跟。
_META_MAX_BODY = 16384

#: 各类错误 → 人类可读归因（`info["error_kind"]`）。
_NET_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("dns", ("getaddrinfo", "nodename", "name or service not known", "no address associated")),
    ("tls", ("certificate", "ssl", "tls", "handshake", "wrong version number")),
    ("timeout", ("timed out", "timeout")),
    ("conn", ("refused", "reset", "aborted", "unreachable", "remote end closed", "broken pipe")),
)


# ---------------------------------------------------------------------------
# 小工具：请求头 / URL / 字节
# ---------------------------------------------------------------------------
def _norm_headers(raw: Any) -> dict[str, str]:
    """把 HTTPMessage / dict / list[tuple] 归一成小写键的 dict（值保持原样字符串）。"""

    out: dict[str, str] = {}
    if raw is None:
        return out
    items: Iterable[Any] = raw.items() if hasattr(raw, "items") else raw
    try:
        for item in items:
            key, value = item
            out[str(key).strip().lower()] = str(value).strip()
    except (TypeError, ValueError):
        return out
    return out


def _request_headers(extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    """组装请求头：浏览器基线 + 调用方覆盖（Host / Content-Length 永远不让覆盖）。"""

    headers = dict(BROWSER_HEADERS)
    for key, value in (extra_headers or {}).items():
        name = str(key).strip()
        if not name or name.lower() in ("host", "content-length"):
            continue
        headers[name] = str(value)
    return headers


def absolute_url(url: str, base_url: str = "") -> str:
    """相对 URL 规范化：`urljoin(base, url)`；没有 scheme 时默认补 `https://`。

    - `absolute_url("/wiki/X", "https://a.org/p?q=1")` → `https://a.org/wiki/X`
    - `absolute_url("//cdn.org/a.js", "https://a.org/")` → `https://cdn.org/a.js`
    - `absolute_url("example.com/a")` → `https://example.com/a`
    - 空 url 但给了 base → 返回 base（canonical 缺失时不至于造出假链接）
    """

    raw = str(url or "").strip()
    base = str(base_url or "").strip()
    if not raw:
        return base
    if raw.startswith("//"):
        scheme = urllib.parse.urlsplit(base).scheme or "https"
        return f"{scheme}:{raw}"
    joined = urllib.parse.urljoin(base, raw) if base else raw
    scheme = urllib.parse.urlsplit(joined).scheme
    if scheme:
        return joined
    return "https://" + joined.lstrip("/")


def _error_kind(exc: BaseException) -> tuple[str, str]:
    """异常 → (kind, 可读说明)。kind ∈ dns / tls / timeout / conn / http / other。"""

    text = f"{type(exc).__name__}: {exc}".strip()
    low = text.lower()
    if isinstance(exc, urllib.error.HTTPError):  # 兜底（正常路径在别处处理）
        return "http", f"HTTP {exc.code} {getattr(exc, 'reason', '')}".strip()
    for kind, needles in _NET_KINDS:
        if any(needle in low for needle in needles):
            return kind, text
    if isinstance(exc, ValueError):
        return "conn", f"URL/响应非法：{text}"
    return "other", text


def _unzip(raw: bytes, headers: dict[str, str]) -> bytes:
    """万一服务端无视 identity 仍然压缩：gzip/deflate 尽力解压，失败原样返回。"""

    if not raw:
        return raw
    encoding = (headers.get("content-encoding") or "").lower()
    if raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            return raw
    if "deflate" in encoding:
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


# ---------------------------------------------------------------------------
# 编码探测与解码
# ---------------------------------------------------------------------------
#: `<meta charset="gbk">`
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([a-zA-Z0-9_\-:.]+)", re.IGNORECASE
)
#: `<meta http-equiv="Content-Type" content="text/html; charset=gb2312">`
_META_HTTP_EQUIV_RE = re.compile(
    rb"<meta[^>]+content\s*=\s*[\"'][^\"']*charset\s*=\s*([a-zA-Z0-9_\-:.]+)", re.IGNORECASE
)
#: Content-Type: text/html; charset=utf-8
_CT_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?\s*([a-zA-Z0-9_\-:.]+)", re.IGNORECASE)

#: 常见别名归一（gb2312/gbk 一律按 gb18030 解，超集更安全）。
_ENCODING_ALIASES = {
    "utf8": "utf-8",
    "utf-8": "utf-8",
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "gb18030": "gb18030",
    "big5": "big5hkscs",
    "iso-8859-1": "cp1252",
    "latin1": "cp1252",
    "latin-1": "cp1252",
    "us-ascii": "ascii",
}


def _bom_encoding(raw: bytes) -> str:
    """按 BOM 判编码（优先于 HTTP 头：有的站点头写错但字节带 BOM）。"""

    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return "utf-16"
    return ""


def _normalize_encoding(name: str) -> str:
    guess = str(name or "").strip().strip("\"'").lower()
    if not guess:
        return ""
    guess = _ENCODING_ALIASES.get(guess, guess)
    try:
        return codecs.lookup(guess).name
    except LookupError:
        return ""


def _charset_from_headers(headers: Any, content_type: str = "") -> str:
    """从 Content-Type 头里取 charset（没有就空串）。"""

    ct = str(content_type or "").strip() or _norm_headers(headers).get("content-type", "")
    match = _CT_CHARSET_RE.search(ct)
    return _normalize_encoding(match.group(1)) if match else ""


def _charset_from_meta(raw: bytes) -> str:
    """从前 8KB 的 `<meta charset>` / `http-equiv` 里取 charset。"""

    head = raw[:8192]
    for pattern in (_META_CHARSET_RE, _META_HTTP_EQUIV_RE):
        match = pattern.search(head)
        if match:
            name = _normalize_encoding(match.group(1).decode("ascii", "ignore"))
            if name:
                return name
    return ""


def _sniff_encoding(raw: bytes, headers: Any = None, content_type: str = "") -> str:
    """猜编码：BOM > HTTP 头 charset > meta charset > UTF-8 试解 > gb18030 > cp1252。

    返回值一定是 `codecs` 认的名字（猜不出时给 `utf-8`，由 :func:`_decode` 兜 replace）。
    """

    bom = _bom_encoding(raw)
    if bom:
        return bom
    declared = _charset_from_headers(headers, content_type)
    if declared:
        return declared
    meta = _charset_from_meta(raw)
    if meta:
        return meta
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    for candidate in ("gb18030", "cp1252"):
        try:
            raw.decode(candidate)
            return candidate
        except UnicodeDecodeError:
            continue
    return "utf-8"


def _decode(raw: bytes, headers: Any = None, content_type: str = "") -> tuple[str, str]:
    """字节 → (文本, 实际使用的编码)。永不抛：最后一级用 `errors="replace"`。

    顺序：BOM → HTTP 头 charset → meta charset → utf-8 → gb18030 → cp1252 → latin-1。
    返回的编码是**真正解成功**的那个（不是声明值），便于如实回报。
    """

    data = raw or b""
    if not data:
        return "", _sniff_encoding(data, headers, content_type) or "utf-8"
    candidates: list[str] = []
    for name in (
        _bom_encoding(data),
        _charset_from_headers(headers, content_type),
        _charset_from_meta(data),
        "utf-8",
        "gb18030",
        "cp1252",
    ):
        if name and name not in candidates:
            candidates.append(name)
    for name in candidates:
        try:
            text = data.decode(name)
        except (UnicodeDecodeError, LookupError):
            continue
        # utf-16/utf-16-le 解码后可能残留 U+FEFF（双 BOM 或 BE/LE 误判），统一剥掉
        return text.lstrip("\ufeff"), name
    return data.decode("latin-1", "replace"), "latin-1"


# ---------------------------------------------------------------------------
# 极简 DOM：够用来选容器 + 排段落，不做规范补全
# ---------------------------------------------------------------------------
#: 空元素：不压栈。
_VOID_TAGS = frozenset(
    {
        "area", "base", "basefont", "br", "col", "embed", "frame", "hr", "img", "input",
        "isindex", "link", "meta", "param", "source", "track", "wbr",
    }
)

#: 整棵子树直接丢弃的标签（导航/页眉页脚/脚本/表单控件）。
_SKIP_TAGS = frozenset(
    {
        "script", "style", "noscript", "template", "svg", "math", "canvas", "iframe",
        "object", "embed", "applet", "head", "meta", "link", "title", "base", "nav",
        "header", "footer", "aside", "form", "fieldset", "legend", "button", "select",
        "option", "optgroup", "textarea", "input", "label", "dialog", "menu",
    }
)

#: 块级标签：进入/离开各补一个换行 → 段落天然分行。
_BLOCK_TAGS = frozenset(
    {
        "address", "article", "blockquote", "br", "caption", "dd", "details", "div", "dl",
        "dt", "fieldset", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6",
        "hr", "li", "main", "ol", "p", "pre", "section", "summary", "table", "tbody",
        "td", "tfoot", "th", "thead", "tr", "ul",
    }
)

#: 保留原始空白的标签（代码块）。
_PRESERVE_TAGS = frozenset({"pre"})

#: 语义上是「噪音区」的 role。
_NOISE_ROLES = frozenset(
    {"navigation", "banner", "contentinfo", "complementary", "search", "menu", "menubar",
     "dialog", "alertdialog", "toolbar"}
)

#: class/id 噪音词（按 token 边界匹配，避免 "commentary" 被当成 "comment"）。
_NOISE_TOKENS = (
    "comment", "comments", "commentlist", "commentform", "sidebar", "sidenav", "side-nav",
    "nav", "navbar", "navigation", "menu", "menubar", "footer", "breadcrumb", "breadcrumbs",
    "share", "sharing", "social", "related", "relatedposts", "cookie", "cookies", "consent",
    "ads", "ad", "advert", "advertisement", "sponsor", "sponsored", "promo", "newsletter",
    "subscribe", "subscription", "popup", "modal", "overlay", "pagination", "pager",
    "toolbar", "skip-link", "skipnav", "sr-only", "visually-hidden", "hidden",
    "editsection", "mw-editsection", "noprint", "printfooter", "catlinks", "jumplink",
    "jump-to-nav", "masthead", "banner", "copyright", "disqus", "outbrain", "taboola",
)
_NOISE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:%s)(?=$|[^a-z0-9])"
    % "|".join(re.escape(token) for token in sorted(_NOISE_TOKENS, key=len, reverse=True)),
    re.IGNORECASE,
)

#: 正文容器优先级（label, 匹配函数）。数字越小越优先。
_CONTAINER_RULES: tuple[tuple[str, str], ...] = (
    ("article", "tag:article"),
    ("main", "tag:main"),
    ("role=main", "role:main"),
    ("#content", "id:content"),
    ("#main-content", "id:main-content"),
    ("#mw-content-text", "id:mw-content-text"),
    ("#bodyContent", "id:bodycontent"),
    (".markdown-body", "class:markdown-body"),
    (".rst-content", "class:rst-content"),
    (".mw-parser-output", "class:mw-parser-output"),
    (".post-content", "class:post-content"),
    (".entry-content", "class:entry-content"),
    (".article-content", "class:article-content"),
    (".article-body", "class:article-body"),
    (".content", "class:content"),
)

#: `<title>` 与 og:title 里的空白归一。
_WS_RE = re.compile(r"[\s\u200b\u00a0]+")
_LINE_WS_RE = re.compile(r"[ \t\u00a0\u200b]+")
_VISIBLE_STRIP_RE = re.compile(
    r"<(script|style|noscript|template|svg|math)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")


class _Node:
    """极简节点：`tag` + 小写 `attrs` + `children`（`_Node` 或 `str`）。"""

    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None, parent: "_Node | None" = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[Any] = []
        self.parent = parent

    def get(self, name: str, default: str = "") -> str:
        return self.attrs.get(name, default)

    def blob(self) -> str:
        """class + id 的小写拼接（去噪匹配用）。"""

        return f"{self.attrs.get('class', '')} {self.attrs.get('id', '')}".strip().lower()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<{self.tag} {dict(self.attrs)} children={len(self.children)}>"


class _TreeBuilder(HTMLParser):
    """把 HTML 流构建成 `_Node` 树（容错：错配的结束标签向上找最近的同名；栈深有上限）。"""

    #: 防止恶意深嵌套把栈撑爆。
    MAX_DEPTH = 256

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document")
        self._stack: list[_Node] = [self.root]

    # -- HTMLParser 回调 ---------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = self._make(tag, attrs)
        if node is None:
            return
        parent = self._stack[-1]
        parent.children.append(node)
        if node.tag not in _VOID_TAGS and len(self._stack) <= self.MAX_DEPTH:
            node.parent = parent
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = self._make(tag, attrs)
        if node is not None:
            self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        name = (tag or "").lower()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == name:
                del self._stack[index:]
                return
        # 找不到同名开标签：忽略（别把整棵树弹空）

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(data)

    # -- 内部 --------------------------------------------------------------
    def _make(self, tag: str, attrs: list[tuple[str, str | None]]) -> "_Node | None":
        name = (tag or "").lower().strip()
        if not name or not re.fullmatch(r"[a-z][a-z0-9:_-]*", name):
            return None
        pairs: dict[str, str] = {}
        for key, value in attrs:
            key_low = (key or "").lower().strip()
            if key_low and key_low not in pairs:
                pairs[key_low] = value if value is not None else ""
        return _Node(name, pairs)


def _parse_html(text: str) -> _Node:
    """解析 HTML 文本 → 根节点。解析器异常时返回只有原文的退化树（永不抛）。"""

    builder = _TreeBuilder()
    try:
        builder.feed(text)
        builder.close()
    except Exception:  # noqa: BLE001 - HTMLParser 对极端脏输入可能抛，退化即可
        fallback = _Node("#document")
        fallback.children.append(text)
        return fallback
    return builder.root


def _is_noise(node: _Node) -> bool:
    """该节点是否整体丢弃（标签 / role / class-id 噪音词）。"""

    if node.tag in _SKIP_TAGS:
        return True
    role = (node.attrs.get("role") or "").lower().strip()
    if role in _NOISE_ROLES:
        return True
    if (node.attrs.get("aria-hidden") or "").lower().strip() == "true":
        return True
    blob = node.blob()
    return bool(blob) and bool(_NOISE_RE.search(blob))


def _iter_elements(root: _Node) -> Iterator[_Node]:
    """**文档顺序**深度优先遍历所有元素节点（迭代实现，避免深树递归爆栈）。

    逆序压栈再弹出，才是「第一个」的语义——MDN 页面里有内联
    `<svg><title>Mozilla</title>`，顺序错了 `_first(root,"title")` 会拿到 SVG 的
    title 而不是 head 里的真标题（这是实测踩到的坑）。
    """

    stack: list[_Node] = [root]
    while stack:
        node = stack.pop()
        if node is not root:
            yield node
        for child in reversed(node.children):
            if isinstance(child, _Node):
                stack.append(child)


def _collect_chunks(root: _Node) -> list[str]:
    """按「去噪 + 块级换行」把子树摊平成文本块列表。

    注意：去噪只作用于**子节点**，`root` 本身不会被跳过——否则
    `_text_of(<title>)` 会因为 title 在 `_SKIP_TAGS` 里而拿到空串。
    """

    out: list[str] = []
    preserve = 0
    stack: list[tuple[str, Any]] = [("enter", root)]
    while stack:
        phase, item = stack.pop()
        if phase == "text":
            out.append(item if preserve else _WS_RE.sub(" ", item))
            continue
        node: _Node = item
        if phase == "exit":
            if node.tag in _PRESERVE_TAGS:
                preserve = max(0, preserve - 1)
            if node.tag in _BLOCK_TAGS:
                out.append("\n")
            continue
        if node is not root and _is_noise(node):
            continue
        if node.tag in _PRESERVE_TAGS:
            preserve += 1
        if node.tag in _BLOCK_TAGS:
            out.append("\n")
        stack.append(("exit", node))
        for child in reversed(node.children):
            stack.append(("text", child) if isinstance(child, str) else ("enter", child))
    return out


def _finish(chunks: Iterable[str]) -> str:
    """文本块 → 规范正文：行内空白压缩、空行丢弃、行首尾去空。"""

    lines: list[str] = []
    for line in "".join(chunks).split("\n"):
        clean = _LINE_WS_RE.sub(" ", line).strip()
        if clean:
            lines.append(clean)
    return "\n".join(lines)


def _text_of(node: _Node) -> str:
    return _finish(_collect_chunks(node))


def _text_len(node: _Node) -> int:
    """只算长度不拼串（选容器时对多个候选做比较，省一次 join）。"""

    total = 0
    for chunk in _collect_chunks(node):
        total += len(chunk.strip())
    return total


def _contains(outer: _Node, inner: _Node) -> bool:
    """`inner` 是否是 `outer` 的后代（用 parent 链）。"""

    node: _Node | None = inner
    while node is not None:
        if node is outer:
            return True
        node = node.parent
    return False


def _matches(node: _Node, rule: str) -> bool:
    kind, _, value = rule.partition(":")
    if kind == "tag":
        return node.tag == value
    if kind == "role":
        return (node.attrs.get("role") or "").lower().strip() == value
    if kind == "id":
        return (node.attrs.get("id") or "").lower().strip() == value
    if kind == "class":
        classes = re.split(r"\s+", (node.attrs.get("class") or "").lower().strip())
        return value in classes
    return False


def _first(node: _Node, tag: str) -> _Node | None:
    for element in _iter_elements(node):
        if element.tag == tag:
            return element
    return None


def _attr(node: _Node | None, name: str) -> str:
    return (node.attrs.get(name) or "").strip() if node is not None else ""


# -- title / canonical / lang / meta refresh ---------------------------------
def _extract_title(root: _Node) -> tuple[str, str]:
    """title 优先 og:title → `<title>` → `<h1>`；返回 (文案, 来源)。"""

    for element in _iter_elements(root):
        if element.tag == "meta" and (element.get("property") or "").lower() == "og:title":
            title = _WS_RE.sub(" ", element.get("content") or "").strip()
            if title:
                return title, "og:title"
    for element in _iter_elements(root):
        if element.tag == "meta" and (element.get("name") or "").lower() == "twitter:title":
            title = _WS_RE.sub(" ", element.get("content") or "").strip()
            if title:
                return title, "twitter:title"
    title_node = _first(root, "title")
    if title_node is not None:
        title = _WS_RE.sub(" ", _text_of(title_node)).strip()
        if title:
            return title, "title"
    heading = _first(root, "h1")
    if heading is not None:
        title = _WS_RE.sub(" ", _text_of(heading)).strip()
        if title:
            return title, "h1"
    return "", ""


def _extract_canonical(root: _Node, base_url: str) -> tuple[str, str]:
    """canonical 取 `<link rel=canonical>`，缺失时退回 og:url；返回 (绝对 URL, 来源)。"""

    effective = _effective_base(root, base_url)
    for element in _iter_elements(root):
        if element.tag == "link" and "canonical" in (element.get("rel") or "").lower():
            href = element.get("href") or ""
            if href.strip():
                return absolute_url(href, effective), "link"
    for element in _iter_elements(root):
        if element.tag == "meta" and (element.get("property") or "").lower() == "og:url":
            href = element.get("content") or ""
            if href.strip():
                return absolute_url(href, effective), "og:url"
    return "", ""


def _effective_base(root: _Node, base_url: str) -> str:
    """`<base href>` 优先于传入的 base_url（HTML 规范语义）。"""

    for element in _iter_elements(root):
        if element.tag == "base":
            href = (element.get("href") or "").strip()
            if href:
                return absolute_url(href, base_url)
    return str(base_url or "")


def _extract_lang(root: _Node) -> str:
    """`<html lang>` → `<meta http-equiv=content-language>`。"""

    html_node = _first(root, "html")
    lang = (html_node.attrs.get("lang") or "").strip() if html_node is not None else ""
    if lang:
        return lang
    for element in _iter_elements(root):
        if element.tag == "meta" and "content-language" in (element.get("http-equiv") or "").lower():
            return (element.get("content") or "").strip()
    return ""


_META_REFRESH_RE = re.compile(r"<meta[^>]+http-equiv\s*=\s*[\"']?\s*refresh[^>]*>", re.IGNORECASE)
_ATTR_CONTENT_RE = re.compile(
    r"content\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", re.IGNORECASE | re.DOTALL
)
_CONTENT_URL_RE = re.compile(r"url\s*=\s*(.+)$", re.IGNORECASE | re.DOTALL)


def _parse_refresh_value(content: str) -> tuple[float, str]:
    """`"0; url=/x"` → (0.0, "/x")；解析不出 URL 就给空串。"""

    text = str(content or "").strip()
    delay = 0.0
    match = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)", text)
    if match:
        try:
            delay = float(match.group(1))
        except ValueError:
            delay = 0.0
    url_match = _CONTENT_URL_RE.search(text)
    target = ""
    if url_match:
        target = url_match.group(1).strip().strip("\"'").strip()
    return delay, target


def find_meta_refresh(text: str) -> tuple[float, str] | None:
    """在（前 200KB）HTML 文本里找 `<meta http-equiv=refresh>`，返回 (延迟秒, 原始 URL)。

    只认带 url= 的 refresh；纯定时刷新（`content="300"`）返回 None。
    """

    head = str(text or "")[:200_000]
    for tag in _META_REFRESH_RE.findall(head):
        match = _ATTR_CONTENT_RE.search(tag)
        if not match:
            continue
        content = next((group for group in match.groups() if group), "")
        delay, target = _parse_refresh_value(content)
        if target:
            return delay, target
    return None


def _refresh_target(body: bytes, headers: dict[str, str], current: str) -> tuple[str, float] | None:
    """从响应体 meta refresh 或 HTTP `Refresh` 头里取下一个 URL（已规范化）。"""

    header_value = headers.get("refresh") or ""
    if header_value.strip():
        delay, target = _parse_refresh_value(header_value)
        if target:
            return absolute_url(target, current), delay
    text, _encoding = _decode(body, headers)
    found = find_meta_refresh(text)
    if found is None:
        return None
    delay, target = found
    return absolute_url(target, current), delay


def _visible_text(text: str, limit: int = 200_000) -> str:
    """粗提可见文本（classify 判 spa-shell 用；不建树，快）。"""

    raw = _VISIBLE_STRIP_RE.sub(" ", str(text or "")[:limit])
    raw = _TAG_RE.sub(" ", raw)
    raw = html_lib.unescape(raw)
    return _WS_RE.sub(" ", raw).strip()


# ---------------------------------------------------------------------------
# 归因
# ---------------------------------------------------------------------------
#: Cloudflare / 挑战页特征。
_CLOUDFLARE_MARKERS = (
    "just a moment",
    "attention required",
    "cf-browser-verification",
    "cf_chl_opt",
    "cloudflare ray id",
    "checking your browser",
    "enable javascript and cookies to continue",
    "ddos protection by cloudflare",
    "cf-error-details",
)

#: 验证码 / 反爬特征（中英）。
_CAPTCHA_MARKERS = (
    "captcha",
    "g-recaptcha",
    "hcaptcha",
    "recaptcha",
    "验证码",
    "安全验证",
    "人机验证",
    "环境异常",
    "滑动验证",
    "antispider",
    "anti-spider",
    "访问过于频繁",
)

#: SPA 壳页特征。
_SPA_MARKERS = (
    "you need to enable javascript",
    "enable javascript to continue",
    "javascript is disabled",
    "please turn on javascript",
    "window.__nuxt__",
    "window.__next_data__",
    "id=\"root\"></div>",
    "id=\"app\"></div>",
    "如果你看到这个页面",
    "加载中",
)

#: WAF/防火墙特征（比 Cloudflare 更广：Akamai / Imperva / AWS WAF / 国产 WAF）。
#: 刻意**不含** "access denied" 这类泛词——站点自己的「无权限」页会被误判成 WAF。
_WAF_MARKERS = (
    "akamai",
    "reference #18",
    "incapsula",
    "imperva",
    "awswaf",
    "aws-waf",
    "request blocked",
    "the requested url was rejected",
    "request unsuccessful",
    "web应用防火墙",
    "安全策略拦截",
    "访问被拦截",
    "防火墙拦截",
)

#: 登录墙 / 付费墙特征（中英）：200 + 长正文也可能只是「订阅后可读」的壳。
_PAYWALL_MARKERS = (
    "subscribe to continue",
    "subscribe now to read",
    "to continue reading",
    "create a free account to continue",
    "already a subscriber",
    "sign in to continue",
    "log in to continue",
    "this content is for subscribers",
    "premium content",
    "订阅后继续",
    "付费阅读",
    "登录后查看",
    "开通会员",
    "仅限会员",
    "试读结束",
)

#: robots / 反爬声明特征（站点用 403 回一句「禁止爬取」）。
_ROBOTS_MARKERS = (
    "robots.txt",
    "user-agent: *",
    "disallow:",
    "automated access is prohibited",
    "禁止爬取",
    "禁止机器人",
    "自动化访问",
    "爬虫禁止",
    "谢绝爬虫",
)

#: 「软 404」标题特征：站点用 200 + 一段「页面不存在」文案回应死链。
#: 实测案例：soundonsound 的文章页经代理抓回 200，标题是
#: 「Sound On Sound - Page or URL not found」，正文 1995 字符——只看长度会误判成 ok。
_SOFT_404_MARKERS = (
    "page not found",
    "page or url not found",
    "404 not found",
    "not found",
    "url not found",
    "页面不存在",
    "找不到页面",
    "页面未找到",
    "文章不存在",
    "内容不存在",
)

#: 软 404 只在这种「短页」上判定（避免把「如何处理 404 错误」这类长文章误杀）。
_SOFT_404_MAX_CHARS = 6000

#: 视作 HTML 的 content-type 片段。
_HTML_TYPES = ("text/html", "application/xhtml", "application/xml", "text/xml", "text/plain")


def _body_text(body: bytes | str, headers: dict[str, str]) -> str:
    """body → 小写文本（用于关键词匹配；二进制也不会炸）。"""

    if isinstance(body, str):
        return body
    return _decode(body or b"", headers)[0]


def _looks_html(body: bytes | str, headers: dict[str, str]) -> bool:
    """粗判是否 HTML：看 content-type，缺失时看开头字节。"""

    content_type = (headers.get("content-type") or "").lower()
    if content_type:
        return any(fragment in content_type for fragment in _HTML_TYPES)
    head = (body[:512] if isinstance(body, bytes) else str(body)[:512].encode("utf-8", "ignore"))
    return head.lstrip()[:1] == b"<"


# ---------------------------------------------------------------------------
# 兜底策略链（确定性、按代价从低到高）
# ---------------------------------------------------------------------------
def request_plan(url: str) -> list[tuple[str, str, dict[str, str]]]:
    """给出「代价从低到高」的抓取计划：`[(标签, 目标 URL, 额外请求头)]`。纯函数，不发网络。

    1. ``direct`` —— 现有浏览器请求头（对绝大多数站就够）；
    2. ``ua-alt`` —— 换 Firefox UA + 补 `Referer`/`Accept-Language`（WAF 常按 UA 黑名单拦）；
    3. ``mobile`` —— 移动端 UA（不少中文站/新闻站对桌面版上登录墙，移动版放行）。

    实测依据（2026-11-29，`data/audit_fetch.py --strategies`）：

    - **浏览器 UA 与旧 `DAH/1.0` 各有胜负**：换浏览器 UA 救回 2 条、也让 2 条变差
      （w3.org 的 PDF、antares.com 对 Chrome UA 直接 403，对 `DAH/1.0` 却放行），
      所以"固定一个 UA"本身就不成立，必须轮换；
    - `ua-alt` 在 UA 敏感站上 3/3 命中；`mobile` 3/3 命中但与 `ua-alt` 载荷完全重合；
    - 曾经设想的 `host-variant`（去/加 www）实测 0/3，`scheme-variant` 唯一命中只是
      http→https 跳转——两条都已删除，不留在代码里占时间；
    - **刻意没有「第三方纯文本镜像」这一档**：实测 9 个候选（allorigins / codetabs /
      whateverorigin / r.jina.ai / wayback / google-cache / textance / 12ft）在本机全部
      不可用（超时、522、403、TLS 失败、或返回自家落地页冒充结果），
      实测记录见 `data/audit_fetch.py --mirrors`。没实测可用的能力不写进代码。
    """

    target = absolute_url(str(url or "").strip())
    plan: list[tuple[str, str, dict[str, str]]] = [("direct", target, {})]
    parts = urllib.parse.urlsplit(target)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return plan
    origin = f"{parts.scheme}://{parts.netloc}/"
    plan.append(("ua-alt", target, {**ALTERNATE_HEADERS, "Referer": origin}))
    plan.append(("mobile", target, dict(MOBILE_HEADERS)))
    return plan


def visible_chars(text: str) -> int:
    """HTML 的可见正文字数（正则粗提，不建树；快速判空壳用）。"""

    return len(_visible_text(str(text or "")))


def looks_like_shell(text: str) -> bool:
    """是不是 JS 空壳页：可见正文不足 :data:`MIN_ARTICLE_CHARS` 且命中 SPA 标记。"""

    raw = str(text or "")
    if not raw or visible_chars(raw) >= MIN_ARTICLE_CHARS:
        return False
    low = raw[:200_000].lower()
    return any(marker in low for marker in _SPA_MARKERS)


#: 失败原因短标签 → 可执行的下一步（模型据此换路，而不是只看到一句「失败了」）。
FAILURE_NEXT: dict[str, str] = {
    "403-waf": "站点在挡非浏览器流量：换搜索引擎快照／该页 PDF／官方 API；不要继续硬试同一入口",
    "403": "确认路径与权限：用 net(get) 看响应体是否站点自定义拒绝，或改官方 API／镜像",
    "robots": "该站 robots 明确禁止抓取：改用其开放 API、官方 PDF 或别的来源，不要继续爬",
    "captcha": "要过人机验证（不支持自动过码）：换镜像／快照，或找该内容的 API／PDF",
    "paywall": "需登录/付费：找公开摘要、官方文档或该页 PDF；不要拿半截内容当全文",
    "rate-limited": "被限流：降低频率或稍后重试；也可以换镜像／API",
    "404": "路径不存在：核对大小写与层级；用站内搜索或 net(api) 探活根路径",
    "5xx": "服务端错误：稍后重试；先用 net(head) 确认服务是否健康",
    "timeout": "调大 params.timeout（≤60s）或换镜像；先用 net(head) 判断是慢还是断",
    "dns": "域名解析失败：核对拼写与 DNS／代理；换官方域名再试",
    "tls": "TLS 握手/证书失败：换 http（仅可信内网）或换镜像；先 net(head) 看是否整站不可达",
    "conn": "连接被拒/重置：端口未监听或被防火墙拦；确认地址端口，或换镜像",
    "redirect-loop": "重定向环：直接用 data.redirects 里的最终地址，别再跟跳转",
    "js-only": "正文由 JS 渲染：找该页的 API/JSON 端点，或换 print/amp/markdown 版本",
    "empty-body": "响应无正文（壳页/空响应）：换镜像或该页 PDF；也可用 net(get) 看原始响应",
    "binary-not-html": "这不是网页：用 net(download, out=…) 存文件，PDF 再用 doc(pdf) 读",
    "policy": "URL 被安全策略拒绝：只能访问 http/https 公网地址",
    "other": "确认 url 可达；持续失败用 net(head) 探活，并换镜像／来源",
}


def _has(haystack: str, markers: tuple[str, ...]) -> bool:
    return any(marker in haystack for marker in markers)


def explain_failure(
    *,
    status: int | None = None,
    text: str = "",
    headers: dict | None = None,
    class_: str = "",
    info: dict | None = None,
) -> tuple[str, str]:
    """把一次失败翻译成 `(reason, next)`：`reason` 机器可读，`next` 可执行。永不抛。

    `reason` 取值（契约）：`403-waf` / `403` / `robots` / `captcha` / `paywall` / `rate-limited` /
    `404` / `5xx` / `timeout` / `dns` / `tls` / `conn` / `redirect-loop` / `js-only` /
    `empty-body` / `binary-not-html` / `policy` / `other`。

    判定顺序是刻意的：**先认「站点自己说的」**（robots/付费墙），再认状态码，最后才认正文长度。
    反例：NCBI 用 403 + 一句 robots 声明；《经济学人》用 200 + 长文 + 订阅墙——
    只看状态码会把两者都写成「鉴权失败，补 Cookie」，对模型是错误的指引。
    """

    info = info or {}
    raw = str(text or "")[:400_000]
    low = raw.lower()
    visual = _visible_text(raw)[:200_000].lower() if raw else ""
    haystack = f"{low}\n{visual}"
    ended = str(info.get("ended_by") or "")
    error_kind = str(info.get("error_kind") or "")
    code = int(status or 0)
    ctype = str((headers or {}).get("content-type") or "").lower()
    textual = (not ctype) or any(tag in ctype for tag in _HTML_TYPES)

    if ended == "redirect-loop":
        reason = "redirect-loop"
    elif code <= 0:
        reason = error_kind if error_kind in ("dns", "tls", "timeout", "conn") else "other"
    elif _has(haystack, _ROBOTS_MARKERS):
        reason = "robots"
    elif code in (401, 403, 451):
        if _has(haystack, _WAF_MARKERS) or _has(haystack, _CLOUDFLARE_MARKERS):
            reason = "403-waf"
        elif _has(haystack, _CAPTCHA_MARKERS):
            reason = "captcha"
        else:
            reason = "403"
    elif code == 429:
        reason = "captcha" if _has(haystack, _CAPTCHA_MARKERS) else "rate-limited"
    elif code in (404, 410):
        reason = "404"
    elif code >= 500:
        reason = "403-waf" if _has(haystack, _WAF_MARKERS + _CLOUDFLARE_MARKERS) else "5xx"
    elif not textual:
        # 200 但类型是 PDF/图片/压缩包：抓到了，但这不是网页
        reason = "binary-not-html"
    elif _has(haystack, _PAYWALL_MARKERS):
        reason = "paywall"
    elif not visual:
        reason = "empty-body"
    elif class_ == "spa-shell" or _has(haystack, _SPA_MARKERS):
        reason = "js-only"
    else:
        reason = "other"
    return reason, FAILURE_NEXT.get(reason, FAILURE_NEXT["other"])


def classify(status: int | None, body: bytes, headers: dict) -> str:
    """给一次抓取归因（见模块文档的契约值）。永不抛。

    关键词只在**可见文本**里找；只有 4xx/5xx（错误页通常很小）才额外扫原始 HTML。
    这条边界是实测踩出来的：MediaWiki 的 JS 里有 `captcha` 字样，扫整份 HTML 会把
    一篇正常的维基条目误判成 `blocked-captcha`。

    判定顺序：网络失败 → 限流 → 未找到 → 验证码 → 403/401/451 → 其他 4xx →
    挑战页标记（即使 200/503）→ 5xx → 3xx → 2xx 正文质量。
    """

    norm = _norm_headers(headers)
    if status is None or int(status or 0) <= 0:
        return "blocked-network"
    code = int(status)
    text = _body_text(body, norm)
    visible = _visible_text(text)
    low = visible.lower()
    # 错误页常把挑战标记放在脚本/注释里，所以 4xx/5xx 才额外看原始 HTML（限 256KB）
    raw_low = text.lower() if code >= 400 and len(text) <= 262_144 else ""

    def has(markers: tuple[str, ...]) -> bool:
        return any(marker in low or (raw_low and marker in raw_low) for marker in markers)

    captcha = has(_CAPTCHA_MARKERS)
    cloudflare = has(_CLOUDFLARE_MARKERS)

    if code == 429:
        return "blocked-captcha" if captcha else "rate-limited"
    if code in (404, 410):
        return "not-found"
    if code in (401, 403, 451):
        return "blocked-captcha" if captcha else "blocked-403"
    if 400 <= code < 500:
        return "not-found"
    # 挑战页可能伪装成 200/503（Cloudflare 常见 503），先认标记再认状态码。
    if captcha and code != 204:
        return "blocked-captcha"
    if cloudflare and code >= 400:
        return "blocked-403"
    if code >= 500:
        return "server-error"
    if 300 <= code < 400:
        return "redirect"
    # 2xx：看正文是否真有料
    if not _looks_html(body, norm):
        return "ok" if body else "spa-shell"
    if len(visible) < MIN_ARTICLE_CHARS:
        return "spa-shell"
    if has(_SPA_MARKERS) and len(visible) < 600:
        return "spa-shell"
    # 软 404：200 + 「页面不存在」标题 + 短正文（站点自己的死链文案）
    if len(visible) < _SOFT_404_MAX_CHARS:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", text[:20000], re.IGNORECASE | re.DOTALL)
        title_low = _WS_RE.sub(" ", title_match.group(1)).strip().lower() if title_match else ""
        if title_low and any(marker in title_low for marker in _SOFT_404_MARKERS):
            return "not-found"
    return "ok"


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """让 urllib 不自动跟跳转：我们要自己记链路、自己判环、自己节制次数。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER: urllib.request.OpenerDirector | None = None


def _opener() -> urllib.request.OpenerDirector:
    """惰性构建 opener（import 期零 I/O、零网络）。"""

    global _OPENER
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(_NoRedirect)
    return _OPENER


def _read_capped(response: Any, limit: int = MAX_BYTES) -> bytes:
    """按上限分块读响应体（8MB 天花板，避免被大文件拖死）。"""

    chunks: list[bytes] = []
    total = 0
    while total < limit:
        chunk = response.read(min(65536, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _open(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes, dict[str, str]]:
    """真正发一次 GET（不跟随重定向）。

    返回 `(status, body, headers_dict)`；**3xx 不当异常**（urllib 抛的 HTTPError 也接住），
    网络层异常照常抛出，由 :func:`fetch_bytes` 归因。
    测试通过替换本函数做离线重放。
    """

    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _opener().open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or response.getcode() or 0)
            return status, _read_capped(response), _norm_headers(response.headers)
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = _read_capped(exc)
        except OSError:
            body = b""
        return int(exc.code or 0), body, _norm_headers(exc.headers)


def fetch_bytes(
    url: str,
    *,
    timeout: float = 15.0,
    max_redirects: int = 5,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int | None, bytes, dict]:
    """GET 一个 URL，跟随跳转（HTTP 3xx + meta refresh），返回 `(status, body, info)`。

    `info` 至少含：`final_url` / `redirects` / `content_type` / `encoding`，另有
    `status_history` / `redirect_kinds` / `used_meta_refresh` / `elapsed_ms` / `error` /
    `error_kind` / `ended_by` / `headers` / `bytes` / `truncated`。

    网络层失败**不抛**：返回 `(None, b"", info)`，`info["error"]` 写清 DNS/TLS/超时/连接故障。
    """

    started = time.perf_counter()
    target = absolute_url(str(url or "").strip())
    info: dict[str, Any] = {
        "url": target,
        "final_url": target,
        "redirects": [],
        "redirect_kinds": [],
        "content_type": "",
        "encoding": "",
        "headers": {},
        "status_history": [],
        "elapsed_ms": 0.0,
        "error": "",
        "error_kind": "",
        "ended_by": "final",
        "used_meta_refresh": False,
        "bytes": 0,
        "truncated": False,
    }
    scheme = urllib.parse.urlsplit(target).scheme.lower()
    if scheme not in ("http", "https"):
        info["error"] = f"仅支持 http/https，收到 {scheme or '空 scheme'}（{target!r}）"
        info["error_kind"] = "scheme"
        info["ended_by"] = "error"
        info["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return None, b"", info

    headers_out = _request_headers(extra_headers)
    budget = max(0, int(max_redirects))
    hops = 0
    meta_hops = 0
    current = target
    seen = {current}
    status: int | None = None
    body = b""

    while True:
        try:
            status, raw, response_headers = _open(current, headers_out, float(timeout))
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            ssl.SSLError,
            socket.timeout,
            TimeoutError,
            OSError,
            ValueError,
        ) as exc:
            info["error_kind"], info["error"] = _error_kind(exc)
            info["ended_by"] = "error"
            status = None
            body = b""
            break
        info["status_history"].append(status)
        info["headers"] = response_headers
        info["content_type"] = response_headers.get("content-type", "")
        info["final_url"] = current
        raw = _unzip(raw, response_headers)
        body = raw

        if status in _REDIRECT_CODES:
            location = (response_headers.get("location") or "").strip()
            if not location:
                info["ended_by"] = "redirect-without-location"
                break
            nxt = absolute_url(location, current)
            if hops >= budget:
                info["ended_by"] = "max-redirects"
                break
            if nxt in seen:
                info["ended_by"] = "redirect-loop"
                break
            seen.add(nxt)
            info["redirects"].append(nxt)
            info["redirect_kinds"].append(f"http-{status}")
            current = nxt
            hops += 1
            continue

        # meta refresh / HTTP Refresh：只在小壳页、短延迟、预算内跟随
        if status < 400 and hops < budget and meta_hops < _META_MAX_HOPS:
            found = _refresh_target(raw, response_headers, current)
            if found is not None:
                nxt, delay = found
                short_enough = (
                    len(raw) <= _META_MAX_BODY
                    or len(_visible_text(_decode(raw, response_headers)[0])) < MIN_ARTICLE_CHARS
                )
                if 0.0 <= delay <= _META_MAX_DELAY and short_enough and nxt not in seen:
                    seen.add(nxt)
                    info["redirects"].append(nxt)
                    info["redirect_kinds"].append("meta-refresh")
                    info["used_meta_refresh"] = True
                    current = nxt
                    hops += 1
                    meta_hops += 1
                    continue
        break

    info["bytes"] = len(body)
    info["truncated"] = len(body) >= MAX_BYTES
    info["encoding"] = _sniff_encoding(body, info["headers"]) if body else ""
    info["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return status, body, info


def _proxy_payload_problem(text: str) -> str:
    """判断代理返回的是不是「它自己的落地页 / 错误页」。空串 = 看着可用。

    为什么必须校验：whateverorigin 的 `/get?url=` 现在无论目标是什么都返回它自己的
    首页（11188 字节、200 OK）。只看状态码+字节数会把它当成「兜底成功」——
    这正是之前的误判来源，所以这里按标题/JSON 报错特征显式拦下来。
    """

    body = str(text or "").strip()
    if not body:
        return "empty"
    head = body[:6000]
    low = head.lower()
    if body.startswith("{") and "<html" not in low[:300]:
        if '"error"' in low or "corsfix_error" in low:
            return "json-error"
        return "json-unexpected"
    match = re.search(r"<title[^>]*>(.*?)</title>", head, re.IGNORECASE | re.DOTALL)
    title = _WS_RE.sub(" ", match.group(1)).strip().lower() if match else ""
    for marker in _PROXY_SELF_MARKERS:
        if marker in title:
            return f"proxy-landing:{marker}"
    return ""


def _proxy_attempt(
    name: str, template: str, kind: str, target: str, timeout: float
) -> dict[str, Any]:
    """试一个代理。成功返回 `{ok, name, body, status, headers, reason}`（永不抛）。"""

    url = template.format(q=urllib.parse.quote(str(target), safe=""), raw=str(target))
    out: dict[str, Any] = {
        "ok": False,
        "name": name,
        "url": url,
        "body": b"",
        "status": None,
        "headers": {"content-type": "text/html; charset=utf-8"},
        "reason": "",
    }
    try:
        status, raw, info = fetch_bytes(url, timeout=timeout, max_redirects=2)
    except Exception as exc:  # noqa: BLE001 - 兜底路径绝不允许抛
        out["reason"] = f"{type(exc).__name__}:{exc}"
        return out
    out["status"] = status
    if status is None:
        out["reason"] = f"unreachable:{(info.get('error') or '')[:80]}"
        return out
    if status >= 400:
        out["reason"] = f"http-{status}"
        return out
    text, _encoding = _decode(raw, info.get("headers"))
    if kind == "json":
        payload: Any = None
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            payload = None
        contents = payload.get("contents") if isinstance(payload, dict) else ""
        upstream = payload.get("status") if isinstance(payload, dict) else None
        if not contents:
            problem = _proxy_payload_problem(text)
            out["reason"] = "no-contents" + (f":{problem}" if problem else "")
            return out
        out["body"] = contents.encode("utf-8", "replace")
        if isinstance(upstream, int) and upstream > 0:
            out["status"] = upstream
        elif isinstance(upstream, str) and upstream.isdigit():
            out["status"] = int(upstream)
    else:
        problem = _proxy_payload_problem(text)
        if problem:
            out["reason"] = problem
            return out
        out["body"] = text.encode("utf-8", "replace")
    out["ok"] = True
    out["reason"] = "ok"
    return out


def _proxy_fetch(url: str, *, timeout: float = 15.0) -> tuple[int | None, bytes, dict]:
    """按 :data:`PROXY_ENDPOINTS` 顺序试服务端读取代理，第一个「载荷合格」的胜出。

    返回 `(status, body, info)`；全失败返回 `(None, b"", info)`，`info["attempts"]`
    记录每个代理为什么不行（用于如实回报兜底可靠性）。
    """

    started = time.perf_counter()
    # 实测：一次成功的 allorigins 抓取用了 ~20s 预算（118KB 正文 + 代理自身排队），
    # 所以每个代理至少给到 20s；同时不超过调用方给的总超时（调用方可用 timeout 收口）。
    per_try = max(6.0, min(float(timeout), 20.0))
    attempts: list[dict[str, Any]] = []
    info: dict[str, Any] = {
        "proxy_url": "",
        "final_url": str(url),
        "redirects": [],
        "content_type": "text/html; charset=utf-8",
        "encoding": "utf-8",
        "headers": {},
        "status_history": [],
        "error": "",
        "error_kind": "",
        "elapsed_ms": 0.0,
        "bytes": 0,
        "truncated": False,
        "used_meta_refresh": False,
        "ended_by": "proxy",
        "attempts": attempts,
        "provider": "",
    }
    for position, (name, template, kind) in enumerate(PROXY_ENDPOINTS[: max(1, int(MAX_PROXY_HOPS))]):
        result = _proxy_attempt(name, template, kind, url, per_try)
        # 实测 allorigins/raw 时通时断（5 次里只有 1 次拿到 118KB 真页面，其余是 522/超时）：
        # 「瞬断」的**首个**代理重试一次；落地页/JSON 报错是确定性失败，不浪费第二次。
        transient = result["reason"].startswith("unreachable") or result["reason"].startswith("http-5")
        if transient and position == 0:
            result = _proxy_attempt(name, template, kind, url, per_try)
            attempts.append({"name": name + "#retry", "ok": result["ok"], "status": result["status"],
                             "reason": result["reason"], "bytes": len(result["body"])})
        attempts.append({"name": name, "ok": result["ok"], "status": result["status"],
                         "reason": result["reason"], "bytes": len(result["body"])})
        if result["ok"]:
            info.update(
                {
                    "proxy_url": result["url"],
                    "provider": name,
                    "status_history": [result["status"]],
                    "bytes": len(result["body"]),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                }
            )
            return result["status"], result["body"], info
    info["error"] = "所有代理均不可用：" + "; ".join(
        f"{item['name']}={item['reason']}" for item in attempts
    )
    info["error_kind"] = "proxy"
    info["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return None, b"", info


# ---------------------------------------------------------------------------
# 正文提取
# ---------------------------------------------------------------------------
def _pick_container(root: _Node) -> tuple[_Node, str, list[str]]:
    """按优先级规则挑正文容器：先取文本最多的候选，再向内收（≥90% 长度且是后代）。

    返回 `(节点, 标签, 备注列表)`。
    """

    notes: list[str] = []
    found: list[tuple[int, str, _Node]] = []
    for priority, (_label, rule) in enumerate(_CONTAINER_RULES):
        for element in _iter_elements(root):
            if _matches(element, rule):
                found.append((priority, _label, element))
    if not found:
        body = _first(root, "body")
        notes.append("no-container:body")
        return (body if body is not None else root), "body", notes

    lengths: dict[int, int] = {}

    def length_of(node: _Node) -> int:
        key = id(node)
        if key not in lengths:
            lengths[key] = _text_len(node)
        return lengths[key]

    _priority0, best_label, best_node = max(
        found, key=lambda item: (length_of(item[2]), -item[0])
    )
    best_len = length_of(best_node)
    # 向内收：容器套容器时取更干净的内层（读起来一样的正文，但少了外层外壳）
    for _ in range(6):
        deeper = [
            (priority, label, node)
            for priority, label, node in found
            if node is not best_node
            and _contains(best_node, node)
            and length_of(node) >= int(best_len * 0.9)
        ]
        if not deeper:
            break
        deeper.sort(key=lambda item: (-length_of(item[2]), item[0]))
        _priority, best_label, best_node = deeper[0]
        best_len = length_of(best_node)
    notes.append(f"container:{best_label}")
    return best_node, best_label, notes


def extract_article(html: str, base_url: str = "") -> dict:
    """从 HTML 提正文：`{"title","text","canonical","lang","ok","notes","chars"}`。

    - 去 script/style/nav/header/footer/aside/表单/评论区（class/id 含 comment/sidebar/
      nav/footer/breadcrumb/share/related 等噪音词的整块）
    - 优先 `<article>` / `<main>` / `[role=main]` / `#content` / `.content` / `.markdown-body`
      / `.rst-content` / `#mw-content-text` / `.mw-parser-output`
    - 段落用换行分隔、行内空白压缩
    - `ok=False` 条件：正文 < :data:`MIN_ARTICLE_CHARS`（记 `short-text:<n>` 备注），
      或空正文（记 `empty`）
    """

    raw = html if isinstance(html, str) else _decode(html or b"")[0]
    root = _parse_html(raw)
    notes: list[str] = []
    container, _label, container_notes = _pick_container(root)
    notes.extend(container_notes)

    text = _text_of(container)
    if not text and container is not root:
        # 选中的容器可能是纯空壳（外壳里放 iframe），退回 body 再试一次
        body = _first(root, "body")
        if body is not None:
            fallback = _text_of(body)
            if len(fallback) > len(text):
                text = fallback
                notes.append("container-fallback:body")

    title, title_from = _extract_title(root)
    if not title:
        notes.append("no-title")
    elif title_from:
        notes.append(f"title-from:{title_from}")

    canonical, canonical_from = _extract_canonical(root, base_url)
    if canonical and canonical_from == "og:url":
        notes.append("canonical-from:og:url")
    lang = _extract_lang(root)
    chars = len(text)

    refresh = find_meta_refresh(raw)
    if refresh is not None and chars < MIN_ARTICLE_CHARS:
        delay, target = refresh
        notes.append(f"meta-refresh:{absolute_url(target, _effective_base(root, base_url))}")
        if delay > _META_MAX_DELAY:
            notes.append(f"meta-refresh-delay:{delay:g}")

    ok = chars >= MIN_ARTICLE_CHARS
    if chars == 0:
        notes.append("empty")
    elif not ok:
        notes.append(f"short-text:{chars}")

    return {
        "title": title,
        "text": text,
        "canonical": canonical,
        "lang": lang,
        "ok": ok,
        "notes": notes,
        "chars": chars,
    }


# ---------------------------------------------------------------------------
# 一步到位：抓 + 解 + 提 + 兜底
# ---------------------------------------------------------------------------
def fetch_article(
    url: str,
    *,
    timeout: float = 15.0,
    allow_proxy_fallback: bool = True,
    strategies: bool = False,
) -> dict:
    """`fetch_bytes` → 按 charset/meta 解码 → `extract_article`，结果另含
    `final_url` / `status` / `class` / `used_proxy` / `via` / `tried` / `reason` / `next`。

    抓取次序由 :func:`request_plan` 决定（直连 → 换 UA/Referer → 移动端 UA）。
    **第一次就成功时与旧版完全等价**（只发一次请求，`via="direct"`）；
    失败才按代价递增继续试，每次尝试都记进 `tried`（如 `direct:403` / `ua-alt:200`）。
    `strategies=False`（默认）保留旧行为：只发一次直连请求，失败才走代理兜底——
    这是已发布的契约（有单测钉着「禁用代理时只发 1 次请求」），不静默改变调用方成本。
    想要"失败后继续换 UA/移动端"，显式传 `strategies=True`；
    :func:`probe` 与 `net` 家族（`dah/kit/netops.py`）都走带兜底链的路径。

    `allow_proxy_fallback=True` 且最终归因为 `blocked-network` / `blocked-403` 时，
    依次试 :data:`PROXY_ENDPOINTS` 里的服务端读取代理，第一个载荷合格的胜出
    （`used_proxy=True`，`proxy_provider` 记录是谁救的）；全部失败则**如实返回**原归因，
    并把每个代理的失败原因写进 `notes`（`proxy-failed:<名字>:<原因>`）。

    失败时另给 `reason`（机器可读短标签，见 :func:`explain_failure`）与 `next`
    （一句可执行的下一步）；`ok` 还要求归因不是 blocked-*（否则 403 的 WAF 长文会被当成正文）。
    """

    plan = request_plan(url) if strategies else [("direct", absolute_url(str(url)), {})]
    deadline = time.perf_counter() + max(6.0, min(90.0, float(timeout) * 2.0))
    # 变体只花「时间预算」而不是按次数：403 站秒回就能多试几条，慢站一次就收手
    variant_budget = max(2.0, min(3.0, float(timeout)))
    chain_started = time.perf_counter()
    tried: list[str] = []
    via = ""
    status: int | None = None
    body = b""
    info: dict[str, Any] = {}
    cls = ""
    best: tuple[int, int | None, bytes, dict, str] | None = None

    for label, target, extra in plan:
        remaining = deadline - time.perf_counter()
        if remaining <= 1.0:
            tried.append(f"{label}:deadline")
            break
        attempt = float(min(float(timeout), remaining))
        status_i, body_i, info_i = fetch_bytes(
            target,
            timeout=attempt,
            extra_headers=extra or None,
        )
        headers_i = _norm_headers(info_i.get("headers"))
        class_i = classify(status_i, body_i, headers_i)
        tried.append(f"{label}:{status_i or info_i.get('error_kind') or 'error'}")
        # 记住「正文最多」的一次：全失败时如实回报它，而不是回报最后一次（可能是空响应）
        if len(body_i) < 2_000_000:
            chars_i = len(_visible_text(_body_text(body_i, headers_i))) if body_i else 0
        else:
            chars_i = len(body_i)
        if best is None or chars_i > best[0]:
            best = (chars_i, status_i, body_i, info_i, class_i)
        if class_i == "ok":
            status, body, info, cls, via = status_i, body_i, info_i, class_i, label
            break
        # 404/410 换 UA 不会变成 200
        if class_i == "not-found":
            break
        kind_i = str(info_i.get("error_kind") or "")
        if kind_i in ("dns", "content-type"):
            break
        if kind_i in ("conn", "timeout", "tls"):
            # 网络层失败：换 UA 救不回来（实测 6 站 × 5 策略 0 命中，超时重试也是 0 救回），
            # 直接如实失败，别把一次调用拖成好几倍超时。
            break
        if time.perf_counter() - chain_started >= variant_budget:
            tried.append("variant:budget")
            break

    if not via and best is not None:
        _, status, body, info, cls = best
    headers = _norm_headers(info.get("headers"))
    if not cls:
        cls = classify(status, body, headers)

    notes: list[str] = []
    used_proxy = False
    proxy_provider = ""
    direct_status, direct_class = status, cls
    proxy_attempts: list[dict[str, Any]] = []
    encoding = info.get("encoding") or ""
    if len(tried) > 1:
        notes.append("tried:" + ",".join(tried))

    if allow_proxy_fallback and cls in ("blocked-network", "blocked-403"):
        if cls == "blocked-network":
            notes.append(f"direct-blocked-network:{info.get('error') or 'unreachable'}")
        else:
            notes.append("direct-blocked-403")
        proxy_status, proxy_body, proxy_info = _proxy_fetch(str(url), timeout=timeout)
        proxy_attempts = list(proxy_info.get("attempts") or [])
        proxy_headers = {"content-type": "text/html; charset=utf-8"}
        if proxy_body:
            proxy_class = classify(proxy_status, proxy_body, proxy_headers)
            if proxy_class in ("ok", "spa-shell"):
                proxy_provider = str(proxy_info.get("provider") or "")
                notes.append(f"proxy:{proxy_provider}:{proxy_class}")
                status, body, headers, cls = proxy_status, proxy_body, proxy_headers, proxy_class
                used_proxy = True
                via = f"proxy:{proxy_provider}"
                encoding = "utf-8"
                info = {
                    **info,
                    "final_url": info.get("final_url") or str(url),
                    "content_type": "text/html; charset=utf-8",
                    "bytes": len(proxy_body),
                }
            else:
                notes.append(f"proxy-blocked:{proxy_class}")
        else:
            for item in proxy_attempts:
                notes.append(f"proxy-failed:{item.get('name')}:{item.get('reason')}")
            if not proxy_attempts:
                notes.append(f"proxy-failed:{proxy_info.get('error') or 'no-provider'}")

    text, used_encoding = _decode(body, headers, info.get("content_type", ""))
    if not encoding:
        encoding = used_encoding
    article = extract_article(text, base_url=info.get("final_url") or str(url) or "")
    notes.extend(article["notes"])
    if used_encoding and used_encoding != encoding:
        notes.append(f"decoded-as:{used_encoding}")

    reason, next_step = "", ""
    ok = bool(article["ok"]) and cls in ("ok", "spa-shell")
    if not ok:
        reason, next_step = explain_failure(
            status=status, text=text, headers=headers, class_=cls, info=info
        )

    result = dict(article)
    result.update(
        {
            "ok": ok,
            "reason": reason,
            "next": next_step,
            "via": via,
            "tried": tried,
            "url": str(url),
            "final_url": info.get("final_url") or str(url),
            "status": status,
            "class": cls,
            "used_proxy": used_proxy,
            "proxy_provider": proxy_provider,
            "proxy_attempts": proxy_attempts,
            "direct_status": direct_status,
            "direct_class": direct_class,
            "encoding": encoding,
            "content_type": info.get("content_type", ""),
            "redirects": list(info.get("redirects") or []),
            "redirect_kinds": list(info.get("redirect_kinds") or []),
            "used_meta_refresh": bool(info.get("used_meta_refresh")),
            "elapsed_ms": info.get("elapsed_ms", 0.0),
            "bytes": info.get("bytes", 0),
            "error": info.get("error", ""),
            "notes": notes,
        }
    )
    return result


def probe(*, timeout: float = 10.0) -> dict:
    """对内置 :data:`PROBE_URLS` 报可达性；**永不抛**（单个 URL 炸了只记 error）。"""

    results: dict[str, dict[str, Any]] = {}
    reachable = 0
    for url in PROBE_URLS:
        started = time.perf_counter()
        try:
            page = fetch_article(url, timeout=timeout, strategies=True)
            entry = {
                "status": page.get("status"),
                "class": page.get("class"),
                "ok": bool(page.get("ok")),
                "chars": page.get("chars", 0),
                "final_url": page.get("final_url", url),
                "used_proxy": bool(page.get("used_proxy")),
                "title": page.get("title", ""),
                "elapsed_ms": page.get("elapsed_ms", 0.0),
                "error": page.get("error", ""),
                "via": page.get("via", ""),
                "tried": list(page.get("tried") or []),
                "reason": page.get("reason", ""),
            }
        except Exception as exc:  # noqa: BLE001 - 探针必须永不抛
            entry = {
                "status": None,
                "class": "blocked-network",
                "ok": False,
                "chars": 0,
                "final_url": url,
                "used_proxy": False,
                "title": "",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "error": f"{type(exc).__name__}: {exc}",
            }
        if entry["ok"]:
            reachable += 1
        results[url] = entry
    return {
        "ok": reachable > 0,
        "reachable": reachable,
        "total": len(PROBE_URLS),
        "results": results,
    }
