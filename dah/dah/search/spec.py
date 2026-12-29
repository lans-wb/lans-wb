"""确定性规范解析：**能算出来的规范地址，不要问搜索引擎**。

## 为什么需要这一层（实测，不是推测）

本机 SearXNG 只有 Bing 一家网页引擎，而 `site:` 操作符被**完全忽略**：
2026-11-22 实测 `HTTP/2 RFC 9113 ...` 与 `... site:rfc-editor.org` 返回**完全相同**的 9 条结果；
`Android APK ... site:developer.android.com` 直接返回 0 条。
所以「限定官方站去搜」这条思路在本机无法用于补召回。

但有两类问题的规范地址是可以**确定性拿到**的：

1. **编号 → 固定 URL**：RFC / PEP / CVE / CWE。直接构造再发一次 HTTP 校验（顺带取到真实标题），
   比任何检索都准，代价只有一次请求，而且天然带 `prior=1.0` 的权威语义。
2. **项目名 → 规范标题检索**（`search_rfcs`）：IETF datatracker 有公开 JSON 接口，
   可以按标题子串精确检索。实测 `zstandard` → 9 条命中，含 RFC 8478 与 RFC 9659；
   而 Bing 侧对 `zstandard frame format spec` 一条规范都召不回来（2026-11-23 实测）。

## 边界

- 只处理「地址能唯一确定」的规范；WHATWG/Android/binutils 这类「站点内某页」不做猜测——
  猜 URL 会造假命中，比查不到更糟。
- `search_rfcs` 的命中**只是标题匹配**，不代表这条规范回答了问题；所以调用方把它当
  `trusted`（位置先验 0.75）而不是 `authority`（0.9）处理，让覆盖率决定名次。
- 取不到就返回空列表，绝不合成一个没验证过的 URL。
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from .degrade import distinctive_tokens
from .hit import Hit, cjk_ratio

#: 编号 → 固定地址的规范族。新增族只加一行模板。
_TEMPLATES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\bRFC[\s\-_]?(\d{3,5})\b", re.I),
     "https://www.rfc-editor.org/rfc/rfc{n}.html", "RFC {n}"),
    (re.compile(r"\bPEP[\s\-_]?(\d{1,4})\b", re.I),
     "https://peps.python.org/pep-{n:04d}/", "PEP {n}"),
    (re.compile(r"\bCVE[\s\-_]?(\d{4})[\s\-_]?(\d{4,7})\b", re.I),
     "https://nvd.nist.gov/vuln/detail/CVE-{y}-{i}", "CVE {y}-{i}"),
    (re.compile(r"\bCWE[\s\-_]?(\d{1,5})\b", re.I),
     "https://cwe.mitre.org/data/definitions/{n}.html", "CWE {n}"),
)

_UA = "dah-spec-resolver/1.0"
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_TIMEOUT = 4.0

#: IETF datatracker 文档检索（公开 JSON，无 key）。`title__icontains` 是**精确子串**匹配。
#: 实测（2026-11-23）：`zstandard` → 9 条，含 RFC 8478 / RFC 9659 / 若干 draft。
_DT_API = "https://datatracker.ietf.org/api/v1/doc/document/"

#: 「这是在问规范」的信号词。**这条闸门是精度的关键**：IETF 标题检索只在
#: 「用户要的是规范/格式/协议」时才值得开，否则纯属往池子里灌噪音。实测反例（2026-11-23）：
#: - `rust borrow checker` → 定位词是 `checker`（7 字符）→ 命中
#:   `IPv6 Web Resource Checker`（一份 hackathon slides），与问题毫无关系；
#: - `phase vocoder phasiness` → 定位词 `phasiness` 在 IETF 标题里根本没有匹配，白花 4.2s；
#: - `python format string` 之类 → 定位词 `python`（6 字符）会去查一堆同名 RFC。
#: 所以三个条件同时满足才发请求：有规范意图 + 无显式编号 + 定位词够长够专。
_SPEC_INTENT = re.compile(
    r"\b(spec|specs|specification|specifications|standard|standards|format|formats|"
    r"protocol|protocols|rfc|wire|proposal|encoding)\b", re.I)
#: 已经有显式编号时交给 `resolve()`（它给的是**算出来并校验过**的地址，比标题检索准得多）。
_EXPLICIT_SPEC_ID = re.compile(r"\b(RFC|PEP|CVE|CWE)[\s\-_]?\d", re.I)
#: 定位词至少要这么长才值得去查标题：`js`/`go`/`python` 这种短词在 IETF 标题里全是噪音。
_RFC_MIN_TOKEN = 8


def _title_of(url: str, timeout: float = _TIMEOUT) -> str:
    """取页面标题；拿不到就抛异常（调用方据此判定「这条规范不可用」）。"""
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定官方站
        raw = resp.read(20000).decode("utf-8", "replace")
    found = _TITLE.search(raw)
    if not found:
        return ""
    return re.sub(r"\s+", " ", found.group(1)).strip()


def resolve(question: str) -> list[Hit]:
    """把问题里出现的规范编号解析成**已验证可访问**的官方页面。"""
    text = question or ""
    hits: list[Hit] = []
    seen: set[str] = set()
    for pattern, template, label in _TEMPLATES:
        for match in pattern.finditer(text):
            groups = match.groups()
            if len(groups) == 1:
                kwargs = {"n": int(groups[0])}
            else:
                kwargs = {"y": groups[0], "i": groups[1]}
            url = template.format(**kwargs)
            if url in seen:
                continue
            seen.add(url)
            try:
                title = _title_of(url)
            except Exception:  # noqa: BLE001 - 取不到就不报这条，绝不编造
                continue
            name = label.format(**kwargs)
            hits.append(
                Hit(
                    title=title or f"{name}（官方页）",
                    url=url,
                    snippet=f"{name} 一手规范正文（确定性解析，已 HTTP 校验）",
                    quality=1.0,
                )
            )
    return hits


def _doc_url(name: str) -> str:
    """datatracker 文档名 → 最该给用户看的那一个地址。

    `rfc8478` 优先给 `rfc-editor.org` 的正文（一手、纯 HTML、不会被 datatracker 的
    导航壳干扰）；`draft-*` 只存在于 datatracker，给 `/doc/<name>/`。
    """
    if name.startswith("rfc") and name[3:].isdigit():
        return f"https://www.rfc-editor.org/rfc/{name}.html"
    return f"https://datatracker.ietf.org/doc/{name}/"


#: 「这是在问规范本体」的信号词。没有它就不进规范目录——否则 `css grid 怎么用`
#: 这类**用法**类问题会被塞一份规范全文链接（规范不是教程）。
_SPEC_ASK = re.compile(r"\b(spec|specs|specification|standard)\b|规范|标准", re.I)

#: 这些词本身**就等于**在问规范（离开规范场景没人会提它们），所以不要求 `_SPEC_ASK`。
#: 反例对照：`fetch` / `url` / `html` / `css grid` 都是日常词，必须配"规范/标准"才进目录。
_SELF_SIGNALING = ("webidl", "ecmascript", "whatwg", "tc39")

#: 规范目录：`(名称正则, 规范 URL, 标题, 校验日期)`。
#:
#: 为什么固定表 + **不做 HTTP 校验**：这些 URL 是标准组织承诺稳定的永久地址
#: （WHATWG 打字域名 / W3C /TR/ / TC39 / WebAssembly 官方 gh-pages）。而它们的
#: 响应时间从 0.5s 到 7.4s 不等（2026-11-23 实测），逐个校验会把 9s 总预算吃光，
#: 还让"问个规范"变成最慢的一次检索。所以这里**用目录换延迟**：
#: 表里的每条 URL 都在 2026-11-23 实测可达并取到了标题（见 `_VERIFIED_ON`），
#: 改动这张表时必须重新实测一次。
_VERIFIED_ON = "2026-11-23"
_KNOWN_SPECS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\bhtml\s*(?:spec|standard|living)\b|\bwhatwg\s*html\b", re.I),
     "https://html.spec.whatwg.org/multipage/", "HTML Standard"),
    (re.compile(r"\bdom\s*(?:spec|standard)\b", re.I),
     "https://www.w3.org/TR/dom/", "DOM Standard"),
    (re.compile(r"\bfetch\s*(?:spec|standard)\b", re.I),
     "https://fetch.spec.whatwg.org/", "Fetch Standard"),
    (re.compile(r"\burl\s*(?:spec|standard)\b", re.I),
     "https://url.spec.whatwg.org/", "URL Standard"),
    (re.compile(r"\bencoding\s*(?:spec|standard)\b", re.I),
     "https://encoding.spec.whatwg.org/", "Encoding Standard"),
    (re.compile(r"\bstreams?\s*standard\b", re.I),
     "https://streams.spec.whatwg.org/", "Streams Standard"),
    (re.compile(r"\becmascript\b|\b(?:es|ecma)\s*[-]?\d{2,4}\s*(?:spec|standard)\b", re.I),
     "https://tc39.es/ecma262/", "ECMAScript Language Specification"),
    (re.compile(r"\bwebassembly\b|\bwasm\b", re.I),
     "https://webassembly.github.io/spec/core/", "WebAssembly Core Specification"),
    (re.compile(r"\bcss\s*grid\b", re.I),
     "https://www.w3.org/TR/css-grid-1/", "CSS Grid Layout Module Level 1"),
    (re.compile(r"\bcss\s*flex(?:box)?\b", re.I),
     "https://www.w3.org/TR/css-flexbox-1/", "CSS Flexible Box Layout Module Level 1"),
    (re.compile(r"\bwebidl\b", re.I),
     "https://www.w3.org/TR/webidl/", "Web IDL Standard"),
    (re.compile(r"\bservice\s*worker\b", re.I),
     "https://www.w3.org/TR/service-workers/", "Service Workers Nightly"),
)


def resolve_known(question: str) -> list[Hit]:
    """把「问某个知名规范」的问题映射到规范目录里的**永久地址**（零网络、零延迟）。

    与 `resolve()`（编号 → 现算 URL + HTTP 校验）互补：这里处理没有编号的规范
    （WHATWG / W3C TR / TC39 / WebAssembly）。

    行为约定：
    - 必须有「要规范」的信号词（`spec`/`standard`/`规范`/`标准`），否则不返回——
      问 `css grid 怎么用` 要的是教程，不是规范全文；
    - 一次最多返回 2 条（目录里同时命中多个时，先命中的优先）；
    - 标题直接用目录里写死的（不取页面标题），snippet 里标出校验日期——
      这样万一某个 URL 将来失效，也能立刻看出它最后一次验证是什么时候；
    - `engines={"spec-catalog"}`，quality 0.9（比编号解析的 1.0 低一档：
      编号是算出来的，目录是查表来的）。
    """
    text = question or ""
    if not text.strip():
        return []
    low = text.lower()
    if not _SPEC_ASK.search(text) and not any(word in low for word in _SELF_SIGNALING):
        return []
    hits: list[Hit] = []
    seen: set[str] = set()
    for pattern, url, title in _KNOWN_SPECS:
        if url in seen or not pattern.search(text):
            continue
        seen.add(url)
        hits.append(Hit(
            title=title,
            url=url,
            snippet=f"{title}（规范目录命中，URL 于 {_VERIFIED_ON} 实测可达）",
            engines={"spec-catalog"},
            quality=0.9,
        ))
        if len(hits) >= 2:
            break
    return hits


def search_rfcs(question: str, *, limit: int = 3, timeout: float = 4.0) -> list[Hit]:
    """按**标题子串**在 IETF datatracker 里查规范，返回已定型的 RFC 优先。

    为什么这条腿必须存在：`zstandard frame format spec` 要的答案是 RFC 8478，
    而本机可用的引擎一条都召不回它（Bing 降级、mwmbl 未收录、官方 API 只按包名索引）。
    datatracker 的 `title__icontains` 是精确子串匹配，一次请求就能把规范本体捞出来。

    **三道闸门（都是实测踩出来的，缺一条就变噪音源）**：

    1. **规范意图**：查询里要有 `spec/format/standard/protocol/wire/encoding/proposal`
       这类词。`rust borrow checker` 没有 → 不开这条腿（否则会拿 `checker` 去查，
       命中一份 `IPv6 Web Resource Checker` 的 hackathon slides）。
    2. **没有显式编号**：带 `RFC 9113` 的问题交给 `resolve()`（算出来的地址更准），
       这里不重复发请求。
    3. **定位词够长够专**：取 `distinctive_tokens()` 里第一个「ASCII 且 ≥8 字符」的词。
       通用词（`format`/`spec`）已被排到末位；`python`（6 字符）这类短词直接不查。

    再叠加两条结果约定：

    - **只收 `rfc*`**；一条 RFC 都没有时才退回草案（新规范常常只有草案，不能一概拒绝）；
    - 标题必须真的含那个定位词（防接口行为变化时混进无关文档）；
    - 任何网络/解析异常都返回 `[]`——这条腿是加分项，不该拖垮整次检索。
    """
    text = question or ""
    if not text.strip() or cjk_ratio(text) >= 0.15:
        return []
    if not _SPEC_INTENT.search(text) or _EXPLICIT_SPEC_ID.search(text):
        return []
    needle = ""
    for token in distinctive_tokens(text):
        if token.isascii() and len(token) >= _RFC_MIN_TOKEN:
            needle = token
            break
    if not needle:
        return []
    url = f"{_DT_API}?format=json&limit=8&title__icontains={urllib.parse.quote(needle)}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 固定官方站
            payload = json.loads(resp.read(200000).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - 这条腿失败不影响主流程
        return []
    objects = payload.get("objects") or []
    if not isinstance(objects, list):
        return []
    finals: list[tuple[int, str, str]] = []
    drafts: list[tuple[int, str, str]] = []
    for item in objects:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
        if not name or not title or needle not in title.lower():
            continue
        is_rfc = name.startswith("rfc") and name[3:].isdigit()
        (finals if is_rfc else drafts).append((0 if is_rfc else 1, name, title))
    rows = sorted(finals) or sorted(drafts)
    hits: list[Hit] = []
    for is_draft, name, title in rows[:max(0, limit)]:
        if is_draft:
            hits.append(Hit(title=f"{title}（I-D {name}）", url=_doc_url(name),
                            snippet=f"IETF 草案 {name}：{title}（datatracker 标题检索）",
                            engines={"ietf-spec"}, quality=0.6))
        else:
            number = name[3:]
            hits.append(Hit(title=f"RFC {number} - {title}", url=_doc_url(name),
                            snippet=f"IETF 正式标准 RFC {number}：{title}（datatracker 标题检索）",
                            engines={"ietf-spec"}, quality=0.95))
    return hits
