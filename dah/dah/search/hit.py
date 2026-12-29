"""搜索结果的数据结构与查询分析（`dah/search/` 的底座）。

这一层只做**纯函数**：没有网络、没有磁盘、没有全局状态。
`Hit` 同时承载网页结果与 API 结果，靠 `engines` 里的标签区分来源
（`bing`/`mdn` 是 SearXNG 引擎名，`so`/`gh`/`npm`/`crates`/`mslearn`/`arxiv` 是直连 API）。
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable

#: 中文停用词（整词剔除；两字以上才参与覆盖度）
ZH_STOP = set(
    "的 了 吗 呢 吧 啊 是 在 我 你 他 她 它 我们 你们 他们 这 那 这个 那个 请 帮我 "
    "帮忙 请问 怎么 如何 什么 为什么 哪个 哪些 可以 能不能 是否 需要 应该 一个 "
    "一些 一下 以及 和 与 或 但是 不过 然后 所以 因为 如果 就 也 都 还 很 太 更 "
    "最 有 没有 要 会 能 这 那里 这里 这些 那些".split())
#: 以疑问/指示词开头的 2 字前缀（滑窗会把「这个参数」整体留下，需要按前缀剔掉）
ZH_PREFIX_STOP = ("这个", "那个", "哪些", "什么", "怎么", "如何", "请问", "一下", "可以", "是否")
EN_STOP = set(
    "a an the of to in on for with and or is are was were be been being do does did "
    "how what why when where which who whom whose can could should would will shall "
    "i you he she it we they me my your our their this that these those please help "
    "need want use using get got make made".split())

#: 域名先验（0~1）：一手文档 ≫ 权威问答 ≫ 代码托管根 ≫ 中文教程/百科
PRIOR: dict[str, float] = {
    "docs.python.org": 1.0, "developer.mozilla.org": 1.0, "learn.microsoft.com": 1.0,
    "doc.rust-lang.org": 1.0, "rust-lang.github.io": 0.95, "docs.searxng.org": 1.0,
    "docs.docker.com": 1.0, "fastapi.tiangolo.com": 1.0, "git-scm.com": 1.0,
    "dev.mysql.com": 1.0, "nginx.org": 1.0, "sqlite.org": 1.0, "react.dev": 1.0,
    "peps.python.org": 0.95, "docs.oracle.com": 0.95, "kubernetes.io": 0.95,
    "stackoverflow.com": 0.92, "serverfault.com": 0.8, "superuser.com": 0.8,
    "python.org": 0.85, "anthropic.com": 0.8, "wikipedia.org": 0.6,
    "arxiv.org": 0.45, "github.com": 0.30, "gitlab.com": 0.30,
    "pypi.org": 0.7, "npmjs.com": 0.7, "crates.io": 0.7,
    "zhuanlan.zhihu.com": 0.35, "zhihu.com": 0.30, "cnblogs.com": 0.35,
    "juejin.cn": 0.35, "csdn.net": 0.25, "runoob.com": 0.20, "baike.baidu.com": 0.15,
    "bilibili.com": 0.10,
    # ---- 中文教育 / 试卷资源（2026-11-24 新增）----
    # 起因：用户反馈「搜高考试卷很弱」。除了英文源污染（已修），另一半原因是
    # 真正含试卷的站点默认只拿 0.35，被 bing 噪声（知乎闲聊、无关论坛）挤掉。
    # 这批站点是**答案本身**所在：真题原卷、答案、解析。
    "gaokao.cn": 1.0, "zxxk.com": 0.95, "51jiaoxi.com": 0.9, "renrendoc.com": 0.85,
    "eol.cn": 0.9, "21cnjy.com": 0.85, "jyeoo.com": 0.85, "doc88.com": 0.75,
    "book118.com": 0.7, "wenku.baidu.com": 0.65, "zujuan.xkw.com": 0.9,
    "gaokao.com": 0.85, "dxzyw.com": 0.9, "newdu.com": 0.5,
    "moegirl.org.cn": 0.15, "wenku.docs.qq.com": 0.55,
    # ---- 一手规范 / 官方参考 ----
    # 这些站的页面上写的**就是答案本身**（RFC、ABI、文件格式、语言规范），
    # 落到 0.35 默认值会让 StackOverflow 的二手转述压在规范前面。
    # 实测（bench_web_search.py --spec）：问 RFC 9113 / APK v2 签名块格式 / ELF r_offset 时，
    # 头名被 stackoverflow.com、github.com 占据，规范站被判成无名站点。
    "rfc-editor.org": 1.0, "datatracker.ietf.org": 1.0, "ietf.org": 0.95,
    "whatwg.org": 1.0, "tc39.es": 1.0, "262.ecma-international.org": 1.0,
    "sourceware.org": 1.0, "refspecs.linuxfoundation.org": 1.0,
    "source.android.com": 1.0, "developer.android.com": 1.0,
    "postgresql.org": 0.97, "go.dev": 1.0, "pkg.go.dev": 0.95,
    "typescriptlang.org": 1.0, "webpack.js.org": 1.0, "nodejs.org": 1.0,
    "docs.kernel.org": 1.0, "llvm.org": 0.97, "developer.arm.com": 1.0,
    "unicode.org": 1.0, "w3.org": 0.97, "pubs.opengroup.org": 1.0,
    "man7.org": 0.9, "docs.rs": 0.85, "redis.io": 1.0, "mongodb.com": 0.95,
    "grpc.io": 1.0, "kotlinlang.org": 1.0, "swift.org": 1.0,
    "cppreference.com": 1.0, "webassembly.org": 1.0, "json-schema.org": 1.0,
    "gnu.org": 0.9, "docs.github.com": 0.97,
}

CODE_HOSTS = ("github.com", "gitlab.com", "gitee.com")
CODE_PAGE_MARKERS = ("/issues/", "/blob/", "/discussions/", "/pull/", "/wiki/", "/releases/")
NOISE_HOSTS = ("b23.tv", "doubleclick", "googleadservices")

_IDENT = re.compile(r"[A-Za-z_][\w.:/()\-]{2,}")


@dataclass
class Hit:
    """一条候选结果。`quality` 是来源自带的可信度信号（0~1），网页结果留默认值。"""

    title: str
    url: str
    snippet: str = ""
    engines: set[str] = field(default_factory=set)
    score: float = 0.0
    why: str = ""
    quality: float = 0.5

    @property
    def host(self) -> str:
        try:
            return urllib.parse.urlparse(self.url).netloc.lower().removeprefix("www.")
        except ValueError:
            return ""

    @property
    def key(self) -> str:
        parsed = urllib.parse.urlparse(self.url)
        return f"{self.host}{(parsed.path.rstrip('/') or '/')}".lower()

    @property
    def registrable(self) -> str:
        parts = self.host.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else self.host

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title, "url": self.url, "host": self.host,
            "snippet": self.snippet[:280], "engines": sorted(self.engines),
            "score": round(self.score, 3), "why": self.why,
        }


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    for chunk in re.split(r"[^\w\u4e00-\u9fff]+", text):
        if not chunk:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]+", chunk):
            out.extend([chunk] if len(chunk) <= 4 else [chunk[i:i + 2] for i in range(0, len(chunk) - 1, 2)])
        else:
            out.append(chunk)
    return out


def informative(text: str) -> list[str]:
    """保序去停用词；标识符排最前（`search_and_activate` 这类词才是有区分度的锚点）。"""
    keep: list[str] = []
    for ident in _IDENT.findall(text):
        low = ident.lower()
        if low not in EN_STOP and ident not in keep:
            keep.append(ident)
    for tok in _tokens(text):
        low = tok.lower()
        if low in ZH_STOP or low in EN_STOP or len(tok) < 2:
            continue
        if tok.startswith(ZH_PREFIX_STOP):
            continue
        if tok not in keep:
            keep.append(tok)
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in keep:
        if tok.lower() not in seen:
            seen.add(tok.lower())
            ordered.append(tok)
    return ordered


def plan_queries(question: str, *, max_variants: int = 3) -> list[str]:
    """备用：把问题拆成聚焦查询。**默认不用于检索**（实测改写是负收益），仅供 A/B 实验。"""
    toks = informative(question)
    variants: list[str] = []
    if toks:
        variants.append(" ".join(toks[:6]))
    latin = re.search(r"[A-Za-z][A-Za-z0-9\-]*(?:\s+[A-Za-z][A-Za-z0-9\-]*){1,4}", question or "")
    if latin:
        variants.append(f'"{latin.group(0)}"')
    if toks:
        variants.append(" ".join(toks[:3]))
    deduped: list[str] = []
    for item in variants:
        if item and item.lower() not in {v.lower() for v in deduped}:
            deduped.append(item)
    return deduped[:max_variants]


def coverage(terms: Iterable[str], text: str) -> float:
    terms = list(terms)
    if not terms:
        return 0.0
    low = text.lower()
    return sum(1 for term in terms if term.lower() in low) / len(terms)


def prior_of(host: str) -> float:
    for domain, value in PRIOR.items():
        if host == domain or host.endswith("." + domain):
            return value
    return 0.35


def is_repo_root(hit: Hit) -> bool:
    """代码托管上的仓库根/用户页：标题常塞满关键词但没有答案。"""
    if not any(hit.host == h or hit.host.endswith("." + h) for h in CODE_HOSTS):
        return False
    path = urllib.parse.urlparse(hit.url).path.strip("/")
    if not path:
        return True
    if any(marker in hit.url for marker in CODE_PAGE_MARKERS):
        return False
    return path.count("/") <= 1


_HOMEPAGE_FILES = ("index.html", "index.htm", "index.php", "home", "default.asp")


def is_homepage(hit: Hit) -> bool:
    """站点首页/产品的导航页：通常不是答案，只是入口。

    实测典型坏结果：问 `python zstandard stream_reader`，Bing 回 python.org 首页
    「Welcome to Python.org」并排第一——域名先验高、位置先验满分，纯靠前两项会一直赢。
    """
    path = urllib.parse.urlparse(hit.url).path.strip("/").lower()
    return path == "" or path in _HOMEPAGE_FILES


#: 章节索引页「最后一段」的特征词：这些位置放的是入口，不是内容本体。
_INDEX_WORDS = frozenset({
    "docs", "doc", "guide", "guides", "api", "reference", "ref", "manual",
    "latest", "stable", "overview", "index", "home", "download", "downloads",
})
#: 语言/地区标签（`zh-cn` / `en-us` / `ja`）：站点的语言入口，同样不是答案。
_LANG_TAG = re.compile(r"^[a-z]{2}(-[a-z]{2,4})?$")
#: 纯版本号段（`3` / `3.13`）：版本入口。
_VERSION_TAG = re.compile(r"^\d+(\.\d+)*$")


def is_index_page(hit: Hit) -> bool:
    """**章节索引页**：以「只是个入口」的短段结尾的页面（比 `is_homepage` 更宽一层）。

    为什么单独一个判定、不并进 `is_homepage`：`is_homepage` 的语义是「站点/产品首页」，
    已经被契约测试钉住（`python.org/downloads/` 不算首页）；而这一层要抓的是**更常见的**
    导航形态——语言入口、版本文档入口、章节目录页。

    实测反例（2026-11-23，`python zstandard stream_reader multi frame`）：
    Bing 第一条是 `docs.python.org/zh-cn/`「Python 3.15.2 documentation」——一个语言索引页，
    两种覆盖率都低（等权 0.20 / 加权 0.19），已经吃了 `low-cov` 的 0.80 惩罚，
    但因为位置先验满分，仍然压过了 PyPI 的 zstandard 包页。**同类因子乘同一个数不改变
    同引擎内部次序**，所以光调"引擎可信度"没用，必须单独识别出"这是入口页"。

    判据（都要求路径以 `/` 结尾，即指向目录；带文件名的页面不算）：
    最后一段是 ① `_INDEX_WORDS` 里的入口词 ② 语言标签 ③ 纯版本号。

    刻意**不**包含的情形（都是常见的一手答案页，误杀代价高）：
    - `pypi.org/project/zstandard/`（最后一段是包名）；
    - `docs.rs/serde/latest/serde/`（最后一段是 crate 名）；
    - `tutorial/` / `learn/` 这类具体教程目录（内容本身就是答案）。
    """
    path = urllib.parse.urlparse(hit.url).path
    if not path.endswith("/"):
        return False
    last = path.rstrip("/").split("/")[-1].lower()
    if not last:
        return False                       # 根路径 → 交给 is_homepage
    return (last in _INDEX_WORDS
            or bool(_LANG_TAG.match(last))
            or bool(_VERSION_TAG.match(last)))


def cjk_ratio(text: str) -> float:
    """中文占比（只看文字字符）。用来判断该走英文 API 还是纯 SearXNG。"""
    chars = [ch for ch in (text or "") if not ch.isspace()]
    if not chars:
        return 0.0
    cjk = sum(1 for ch in chars if "\u4e00" <= ch <= "\u9fff")
    return cjk / len(chars)


def topic_key(url: str) -> str:
    """把「**同一份文档**的不同语言/版本/镜像」归成同一个 key。

    为什么需要（2026-11-29 实测）：文档站的本地化与多版本路径会批量占满结果位。
    查 `python asyncio create_task documentation` 时，Bing 前 32 条里有 **6 条**是同一个
    `library/asyncio.html`（`/3.12/`、`/fr/3.8/`、`/fr/3.9/`、`/fr/3/`、`/ja/3.8/`、`/3.8/`），
    每条都拿到 1.0 域名先验 + 高位置先验，把真正讲 `create_task` 的 4 条
    （StackOverflow / Wikipedia）全挤到第 21 名开外。用户只要看**一份**，其余 5 个名额纯属浪费。

    归一化规则（只认 URL，不看内容，确定性）：
    - 去掉路径里的语言段（`fr` / `zh-cn` / `en-us`，复用 `_LANG_TAG`）与版本段
      （`3.12` / `3`，复用 `_VERSION_TAG`）；
    - 末段 `index.html` / `index.htm` 视为无文件名；
    - **末段（文件名）必须保留**：`pypi.org/project/js/` 与 `pypi.org/project/io/` 是两个包，
      不能因为 `js` 长得像语言标签就被合并成同一份文档。
    """
    parsed = urllib.parse.urlparse(url or "")
    host = parsed.netloc.lower().removeprefix("www.")
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        return f"{host}/"
    last = parts[-1].lower()
    if last in _HOMEPAGE_FILES:
        last = ""
    dirs = [part for part in parts[:-1]
            if not _LANG_TAG.match(part.lower()) and not _VERSION_TAG.match(part.lower())]
    return f"{host}/" + "/".join(dirs + ([last] if last else []))
