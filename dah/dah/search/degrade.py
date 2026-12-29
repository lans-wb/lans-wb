"""上游检索降级判定：把「引擎返回垃圾」和「引擎返回正常结果」确定性分开。

## 这一层治的是什么

本机网页检索只有 Bing 一家（见 `dah/search/__init__.py` 的诚实边界），而 Bing 在中文网络
环境下会整片退化。实测（2026-11-22）：

1. `zstandard frame format spec` → `www.zhihuishu.com`（智慧树在线教育）、`online-dice.com`、
   百度贴吧《Divirtual!》汉化求助帖；
2. `webassembly tail call proposal` → 成人短剧站 `aiduanju.blog` / `hongdouapp.com` / `reel-store.com`；
3. `phase vocoder phasiness`、`phase vocoder`、`phase` 三个查询返回**同一批词典页**
   （`dictionary.cambridge.org` / `merriam-webster.com` / `baike.baidu.com/item/phase` /
   `iciba.com` / `eudic.net` / `koolearn.com` / `collinsdictionary.com` / `global.bing.com/dict`）。

`rank.py` 只能在**候选池内部**重排，判断不了「整个池子都是垃圾」；`fuse()` 的 `degraded`
字段只反映**请求失败**，不反映「请求成功但内容跑题」。这一层补的就是后者：只看 URL 域名 +
查询词覆盖度 + 结果数量，给出 `ok` / `suspect` / `degenerate` 三档和**可解释的 reason**，
让上层决定「换源重试 / 换查询改写 / 如实降级」。

## 判定规则（顺序即优先级，`assess` 逐条短路）

| # | 条件 | verdict | reason |
|---|------|---------|--------|
| 1 | `n == 0` | degenerate | `empty` |
| 2 | 词典域占比 ≥ 0.6 **且** 查询实词 ≥ 2 | degenerate | `dictionary-hijack` |
| 3 | `junk_ratio >= 0.5` | degenerate | `junk:<类别>` |
| 4 | `rare_recall == 0` **且** 实词 ≥ 2 **且** `n >= 3` | degenerate | `rare-token-miss:<token>` |
| 5 | `coverage < 0.34` 且 `n >= 5` | degenerate | `off-topic` |
| 6 | 前 5 条的 `rare_recall == 0`（但整池有） | suspect | `head-rare-miss:<token>` |
| 7 | `0.34 <= coverage < 0.6` | suspect | `low-coverage` |
| 8 | `distinct_domains <= 1` 且 `n >= 5` 且 `coverage < 1.0` | suspect | `single-domain` |
| 9 | 其它 | ok | `ok` |

规则 2 排在 3 前面是**故意的**：词典域本身就在 `junk_domains()` 里，若先算 junk_ratio，
词典劫持永远只会显示成笼统的 `junk:dictionary`，「三个查询回同一批词典页」这个特征就丢了。
更具体、更可诊断的规则优先。规则 2 的「实词 ≥ 2」是护栏：单个词（`phase`）查词典是**正常
需求**，只有多词技术查询被词典页淹没才算劫持。

规则 4 的 `n >= 3` 同样是护栏（一个查询只回 1~2 条时，`rare_recall` 的样本太小，判死会误杀）；
规则 6 只判 `suspect` 不判死——「头部缺词」是强提示，但池子深处可能就有答案。

## 两种覆盖率（别混用）

| 函数 | 权重 | 用在哪 | 回答的问题 |
|---|---|---|---|
| `coverage(query, hits)` | 每个实词**等权** | `assess()` 判整池 | 「查询词被覆盖了多少」 |
| `weighted_coverage(query, text)` | 按定位价值加权（`token_weights`） | 单条候选打分（`rank._api_score`）、`rank_v2` 的 low-cov 护栏 | 「**这一条**是否在讲用户问的东西」 |

为什么必须分开：等权覆盖率会被通用词骗——`zstandard frame format spec` 里
`DIN SPEC 91380 … Metadata Format` 靠 `SPEC`+`Format` 拿到 0.50，而它一次都没提过 `zstandard`。
判「整池是否跑题」时等权是合理的（问的是覆盖），判「哪一条最贴题」时必须加权。

## 已知边界（不假装能力）

- 这是**启发式**，不是语义判断：它不知道「命中页是否真的回答了问题」，只知道「域名是否在
  黑名单里」和「查询词是否出现在标题/URL/摘要里」。
- `junk_ratio` 只看域名，不看页面内容；域名黑名单来自实测，宁可漏判也不误杀正规技术站。
- 小样本盲区：`n < 5` 且命中全是无关**非垃圾**站时，按规则表仍判 `ok`（规则 5 明确要求
  `n >= 5`）；此时上层应结合引擎自带的 `degraded` / `errors` 一起看。
- 权重是**可解释的手工口径**（长度/数字/符号/通用词地板），不是学习出来的；它的作用是
  「别让 `format` 和 `zstandard` 同权」，不是精确的语义相关度。

单测：`tests/test_search_degrade.py`（离线、零网络）。
"""

from __future__ import annotations

import re
import urllib.parse

from .hit import EN_STOP, ZH_PREFIX_STOP, ZH_STOP, Hit

__all__ = ["CATEGORIES", "assess", "blob_of", "coverage", "coverage_with_weights", "has_term",
           "junk_domains", "junk_ratio", "pick_best", "pool_anchor", "pool_df",
           "rewrite_variants", "token_weights", "tokens", "weighted_coverage"]

#: 垃圾类别词表。`gambling` / `fake-shop` 目前**没有**实测确认的域名，故意留空
#: （2026-11-22 的实测只抓到词典、成人短剧、教育门户三类）——宁可漏判也不误杀。
#: 以后抓到实证，往 `_JUNK` 里加一行即可，无需改规则。
CATEGORIES = ("adult", "gambling", "fake-shop", "spam", "dictionary", "edu-portal")

#: 域名 → 垃圾类别。**只放实测确认过的域名**（2026-11-22 本机 Bing 实测 + 仓库里已有的
#: `data/baseline_search.py` 实测正则 + `dah/search/rank.py` 的 `NOISE_HOSTS`）。
#: 子域自动匹配（`baike.baidu.com` 命中 `baidu.com`），最长后缀优先。
_JUNK: dict[str, str] = {
    # ---- dictionary：词典 / 翻译 / 词条站 ----
    # 实测坏结果的来源：查 `phase vocoder phasiness` 时回来的是这些站的「phase 释义」。
    "dictionary.cambridge.org": "dictionary",
    "merriam-webster.com": "dictionary",
    "dictionary.com": "dictionary",
    "thesaurus.com": "dictionary",
    "collinsdictionary.com": "dictionary",
    "iciba.com": "dictionary",
    "eudic.net": "dictionary",
    "koolearn.com": "dictionary",
    "global.bing.com": "dictionary",
    "baike.baidu.com": "dictionary",
    # ---- spam：垃圾站 / 内容农场 / 广告跳转 ----
    "online-dice.com": "spam",
    "baidu.com": "spam",            # 贴吧/知道/文库/百家号：技术问题上的 SEO 噪音
    "b23.tv": "spam",               # rank.py NOISE_HOSTS 里已按噪音丢弃
    "doubleclick.net": "spam",      # 同上（NOISE_HOSTS: doubleclick）
    "googleadservices.com": "spam", # 同上（NOISE_HOSTS: googleadservices）
    # ---- adult：色情 / 成人短剧 ----
    "aiduanju.blog": "adult",
    "hongdouapp.com": "adult",
    "reel-store.com": "adult",
    # ---- edu-portal：在线教育门户 ----
    "zhihuishu.com": "edu-portal",
}

#: 误杀护栏：这些子域属于上面大域的**正规开发者入口**，不算垃圾。
#: 例：`baidu.com` 整体算内容农场，但 `pan.baidu.com` 的开放平台文档是真文档。
_NON_JUNK_SUBDOMAINS = ("pan.baidu.com", "ai.baidu.com", "developer.baidu.com")

#: 一条候选词：ASCII/数字/技术符号组成的串（认 `c++` / `c#` / `node.js` / `.net` / `f#`），
#: 或一段连续中文。开头允许一个点是为了 `.net`；纯符号串（`---`）不会命中。
_TERM = re.compile(r"[A-Za-z0-9_.+#\-]*[A-Za-z0-9+#][A-Za-z0-9_.+#\-]*|[\u4e00-\u9fff]+")
#: 中文按虚词切开，避免「的/在/和」把两个真词粘成一个永远匹配不上的假 token。
_CJK_SPLIT = re.compile(r"[的了着过吗呢吧啊和与或及就把被给让对从而并且如果但是所以因为在是]")
_CJK_ONLY = re.compile(r"[\u4e00-\u9fff]+")
_PURE_NUMBER = re.compile(r"[0-9]+")
#: 纯数字至少这么长才当实词（`9113` 规范号 / `5000` 金额 / `2024` 年份留，`3` / `42` 丢）。
_MIN_NUMBER_CHARS = 4
#: 改写时识别的英文词（保留 `+`/`#`/`.` 以便 `c++`、`node.js` 不被拆开）
_EN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_+#.\-]*")
_SPACES = re.compile(r"[ \t]+")

#: 生成出来的变体长度上限（原查询本身不受限，永远保留）
_MAX_VARIANT_CHARS = 160

#: verdict 优先级：越小越好（用于 `pick_best` 排序）
_VERDICT_RANK = {"ok": 0, "suspect": 1, "degenerate": 2}


# ---------------------------------------------------------------- 查询分词


def _cjk_terms(run: str) -> list[str]:
    """中文串 → 实词。≤4 字整词保留，长串按 2 字切块（中文没有空格，只能这样近似）。"""
    out: list[str] = []
    for piece in _CJK_SPLIT.split(run):
        if not piece or piece in ZH_STOP:
            continue
        for prefix in ZH_PREFIX_STOP:  # 「这个参数」/「怎么用」这种疑问前缀先剥掉
            if piece.startswith(prefix):
                piece = piece[len(prefix):]
                break
        if len(piece) < 2 or piece in ZH_STOP:
            continue
        if len(piece) <= 4:
            out.append(piece)
        else:
            out.extend(piece[i:i + 2] for i in range(0, len(piece) - 1, 2))
    return out


def _ascii_term(raw: str) -> str:
    """ASCII 候选串归一：小写、去首尾的连接符/句点（保留 `c++`、`c#`、`.net`）。"""
    return raw.strip("-").rstrip(".-").lower()


def tokens(query: str) -> list[str]:
    """查询的实词 token（小写、去停用词、去纯数字、保留技术符号、去重保序）。

    - 停用词走 `hit.py` 的 `EN_STOP` / `ZH_STOP` / `ZH_PREFIX_STOP`，与排序层同一套口径；
    - **单/两位**纯数字（`3`）丢掉，**四位以上**纯数字保留：`9113`（RFC 编号）、
      `5000`（起征点/金额）这类是查询里最硬的定位符，丢掉等于把「RFC 9113」降级成「RFC」。
      实测依据（2026-11-29）：`RFC 9113 HTTP/2 maximum header list size` 的候选池里
      `9113` 只出现在 7/73 条上，是全池最有区分度的词，但旧口径把它当噪声丢了，
      于是定位词只能退而求其次选中 `size`（4/73，纯属巧合），真正的 RFC 9113 相关页拿不到豁免。
    - 带小数点的版本号（`3.13`）一直保留：它本来就是 `_TERM` 的单一 token；
    - 技术符号保留：`c++` / `c#` / `node.js` / `.net` / `f#-ish`；
    - 中文：按虚词切分，2~4 字整词保留，长串按 2 字切块；
    - 去重保序，空查询返回 `[]`。
    """
    out: list[str] = []
    seen: set[str] = set()
    for match in _TERM.finditer(query or ""):
        raw = match.group(0)
        if _CJK_ONLY.fullmatch(raw):
            items = _cjk_terms(raw)
        else:
            term = _ascii_term(raw)
            pure_number = bool(term) and bool(_PURE_NUMBER.fullmatch(term))
            if not term or term in EN_STOP or (pure_number and len(term) < _MIN_NUMBER_CHARS):
                items = []
            else:
                items = [term]
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _has_cjk(text: str) -> bool:
    """串里是否含汉字（中文没有词边界，只能整串子串匹配）。"""
    return any("\u3400" <= ch <= "\u9fff" for ch in text)


def _blocks(neighbour: str, term_edge: str) -> bool:
    """相邻字符是否**打断**这个词的匹配（`_term_in` 的边界判定，单独成函数便于复核）。"""
    if not neighbour:
        return False
    if neighbour.isascii() and (neighbour.isalpha() or neighbour == "_"):
        return True
    if neighbour.isascii() and neighbour.isdigit():
        # 只有词本身那一端也是数字时才算打断：`350` 不命中 `3500`，
        # 但 `vue` 命中 `vue3`、`python` 命中 `python3`（版本号不是另一个词）。
        return term_edge.isdigit()
    return False


def _term_in(term: str, blob: str) -> bool:
    """token 是否**作为独立词**出现在已小写化的 blob 里。

    为什么不能裸子串匹配（2026-11-22 实测的假阳性）：
    问 `zstandard frame format spec` 时，朴素子串覆盖率算出 **1.00**，可是前 5 条里
    3 条是 `FORMAT (Transact-SQL)`、`Standard numeric format strings - .NET`、
    `VideoFrame: format property` —— 它们只是靠 `format` / `standard` 撞上的，
    而 `standard` 更是命中了查询词 `zstandard` 的**内部**。覆盖率虚高到 1.00，
    判定层就永远发现不了「这一批结果整体跑题」。

    分三类处理：
    - 含汉字 → 子串匹配（中文无词边界，且我们已按 2 字块切分）；
    - 带符号 token（`c++` / `c#` / `node.js` / `.net`）→ 子串匹配：它们在标题和 URL 里
      通常被 `/`、`-`、`_`、空格包围，强行加 `\\b` 反而漏命中；
    - 纯字母数字 → 严格的 ASCII 词边界（`rust` 不命中 `trust`）。

    **边界判定不能用 `isalnum()`**（2026-11-29 修）：汉字与全角字符的 `isalnum()` 也是
    `True`，于是「中文页面上的英文词/数字」永远匹配不上。实测三处判据全错：

    | 查询 | 命中页标题 | 旧口径 |
    |---|---|---|
    | `个税起征点 5000` | `个税起征点5000元` | `5000` 后面是 `元` → 判未命中 |
    | `高铁 最高运营时速 350` | `中国高铁,全球唯一,极速350公里!` | 同上 |
    | `Vue3 响应式原理 Proxy` | `Vue3 响应式系统是如何实现依赖收集的` | `vue` 后面是 `3` → 判未命中 |

    这直接影响 `coverage()` / `assess()` 的判定与 `rank_v2` 的 low-cov 护栏：
    中文页面的加权覆盖率被系统性低估，好页面被当成导航页压掉。
    """
    if not term or not blob:
        return False
    if _has_cjk(term) or not term.isalnum():
        return term in blob
    start = 0
    while True:
        index = blob.find(term, start)
        if index < 0:
            return False
        before = blob[index - 1] if index else ""
        after_index = index + len(term)
        after = blob[after_index] if after_index < len(blob) else ""
        if not _blocks(before, term[0]) and not _blocks(after, term[-1]):
            return True
        start = index + 1


def has_term(term: str, text: str) -> bool:
    """公开版的 `_term_in`：判断一个实词是否作为独立词出现在文本里（大小写不敏感）。

    给排序层用（`rank.py` 要判断「这条候选是否含定位词」），避免跨模块去碰私有函数。
    """
    return _term_in(term, (text or "").lower())


def blob_of(hit: Hit) -> str:
    """一条候选的检索面：`title + url + snippet`，小写。

    与 `_blob_of(hits)` 完全同一口径（那个是把它拼起来），保证「池级覆盖率」与
    「单条判定」看的是同一份文本。不含域名：域名由 `hit.PRIOR` 单独评估。
    """
    return f"{hit.title} {hit.url} {hit.snippet}".lower()


def _blob_of(hits: list[Hit]) -> str:
    """把所有命中的 title+url+snippet 拼成一个可检索的小写串。"""
    return " ".join(f"{hit.title} {hit.url} {hit.snippet}" for hit in hits).lower()


def coverage(query: str, hits: list[Hit]) -> float:
    """0~1：查询实词有多少比例**作为独立词**出现在命中结果的 title+url+snippet 里。

    匹配规则见 `_term_in`：ASCII 实词按词边界（`standard` 不命中 `zstandard`），
    中文按子串（已切 2 字块），带符号 token 按子串。

    两个刻意的边界：
    - **无实词**（空查询 / 全是停用词，如 `怎么用`）→ 返回 `1.0`：没有东西可漏，
      不能因为「没查询词」就判跑题；
    - **没有任何命中** → 返回 `0.0`：真的一条都没覆盖到。
    """
    terms = tokens(query)
    if not terms:
        return 1.0
    if not hits:
        return 0.0
    blob = _blob_of(hits)
    return sum(1 for term in terms if _term_in(term, blob)) / len(terms)


#: 区分度低的技术通用词：它们几乎出现在任何同话题页面里，不能用来判断「是否跑题」。
#: 反例（实测）：`zstandard frame format spec` 里 `format` / `spec` 命中了
#: `FORMAT (Transact-SQL)` 和 `DIN SPEC 91380`，靠它们判「相关」等于没判。
_GENERIC_TECH = frozenset({
    "format", "spec", "specs", "error", "errors", "impl", "implementation", "example",
    "examples", "usage", "guide", "tutorial", "documentation", "docs", "reference",
    "api", "api's", "function", "functions", "method", "methods", "class", "module",
    "package", "library", "version", "release", "install", "setup", "config",
    "configuration", "option", "options", "parameter", "params", "argument", "args",
    "file", "files", "data", "type", "types", "value", "values", "string", "strings",
    "list", "dict", "object", "test", "tests", "testing", "bug", "issue", "fix",
    "problem", "question", "answer", "difference", "differences", "vs", "how", "why",
    "what", "which", "best", "practice", "practices", "performance", "fast", "slow",
    # ---- 文件格式词（2026-11-29）----
    # 它们在查询里通常只是「我要这种**文件**」的限定词，不是主题：
    # `高考数学试卷 pdf` 的主题是「高考数学试卷」，`pdf` 只是想要的载体。
    # 不压它们的代价很具体：`pool_anchor()` 会把 `pdf`（df 6/27，比 `试卷` 的 8/27 更稀有）
    # 选成定位词，于是「讲试卷但只给在线看/图片」的正确页面全被当成缺词页面重罚。
    # 注意 `json` / `csv` / `xml` 不在此列：它们经常**就是**主题（`python json parse`）。
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "epub",
    # 文献载体词同理：`YOLO 目标检测 论文` 的主题是 YOLO 与目标检测，不是"论文"这个体裁。
    "paper", "papers", "article", "articles",
})


def distinctive_tokens(query: str) -> list[str]:
    """查询里最能定位主题的 token，按区分度**降序**返回。

    打分直觉（全部可解释，不做学习）：
    - 命中 `_GENERIC_TECH` 的扣 2.0：`format`/`error`/`example` 这类词到处都是；
    - 英文越长的词越专用（`zstandard` 比 `frame` 强），封顶 2.0；
    - 含数字加 0.5（版本号 `3.13`、规范号 `9113` 是最硬的定位符）；
    - 含 `+ # . _ -` 加 0.5（`c++`、`node.js`、`wasm-tail-call` 唯一性强）；
    - 中文 2~4 字实词给 1.0 起步（汉字信息密度高，但 2 字块有歧义，不给满）。
    同分按出现顺序，保证确定性。
    """
    terms = tokens(query)
    if not terms:
        return []
    scored: list[tuple[float, int, str]] = []
    for index, term in enumerate(terms):
        score = 0.0
        if term in _GENERIC_TECH:
            score -= 2.0
        if _has_cjk(term):
            score += 1.0 + 0.1 * min(4, len(term))
        else:
            score += min(2.0, len(term) / 5.0)
            if any(ch.isdigit() for ch in term):
                score += 0.5
            if any(ch in term for ch in "+#._-"):
                score += 0.5
        scored.append((score, index, term))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [term for _score, _index, term in scored]


#: 通用词的权重地板：它们仍参与匹配（少一个也算漏），但**不足以把一条跑题结果抬起来**。
_GENERIC_WEIGHT = 0.15


def token_weights(query: str) -> dict[str, float]:
    """每个实词的「定位价值」权重（`_GENERIC_WEIGHT` ~ 1.0），用于**加权**覆盖率。

    为什么不能像 `coverage()` 那样每词等权：等权覆盖率会被通用词骗。
    实测坏结果：查 `zstandard frame format spec` 时 Crossref 回来
    `DIN SPEC 91380 Serious Games Metadata Format` —— 标题里 `SPEC` / `Format` 两个字
    全中，等权覆盖 2/4 = 0.50，于是它靠「源内第一名 + 半覆盖」稳坐头名，
    而查询真正唯一的定位词 `zstandard` 一次都没出现。加权后同一条只剩
    `(0.15 + 0.15) / 2.00 = 0.15`，排序层就压得住了（见 `rank._api_score`）。

    权重口径（全部可解释，不学习）：
    - 命中 `_GENERIC_TECH` 的压到 `_GENERIC_WEIGHT`（`format`/`spec`/`error`/`function`…）；
    - 英文按长度给 `0.2 + len/10`（封顶 1.0）：`frame` 0.7、`zstandard` 1.0；
    - 含数字 +0.15（`3.13`、`9113` 这类版本号/规范号最硬），含 `+ # . _ -` +0.15（`c++`、`node.js`）；
    - 中文按 `0.5 + 0.1 * min(4, len)`（2 字 0.7、4 字 0.9）：汉字密度高，但 2 字块有歧义，不给满；
    - 结果四舍五入到 4 位、封顶 1.0；空查询返回 `{}`。
    """
    weights: dict[str, float] = {}
    for term in tokens(query):
        if term in _GENERIC_TECH:
            weights[term] = _GENERIC_WEIGHT
            continue
        if _has_cjk(term):
            value = 0.5 + 0.1 * min(4, len(term))
        else:
            value = 0.2 + min(0.8, len(term) / 10.0)
            if any(ch.isdigit() for ch in term):
                value += 0.15
            if any(ch in term for ch in "+#._-"):
                value += 0.15
        weights[term] = round(min(1.0, value), 4)
    return weights


def weighted_coverage(query: str, text: str) -> float:
    """0~1：查询实词的**加权**命中比例（权重见 `token_weights`）。

    与 `coverage()` 的差别只在分母/分子带权：一条只命中 `format`/`spec` 这类通用词的页面
    只能拿到接近 0 的分，命中 `zstandard` 才拿高分。用于「按贴合度给候选打分」的场景
    （API 候选融合、单条候选复核）；`assess()` 判整池是否跑题仍用等权 `coverage()`，
    因为那一步问的是「查询词有没有被覆盖」，不是「哪一条最贴题」。

    边界与 `coverage()` 一致：**无实词** → `1.0`（没有东西可漏）；
    **文本为空** → `0.0`（一个词都没命中）。
    """
    return coverage_with_weights(token_weights(query), text)


def coverage_with_weights(weights: dict[str, float], text: str) -> float:
    """`weighted_coverage` 的主体：用**已算好**的权重对一个文本求加权覆盖率。

    单独暴露是为了批量场景（`rank.rank_v2` 要给几十条候选打分）：
    `token_weights()` 每次都要重新分词，逐条重算纯属浪费。
    """
    total = sum(weights.values())
    if not weights or total <= 0:
        return 1.0
    low = (text or "").lower()
    if not low:
        return 0.0
    return sum(weight for term, weight in weights.items() if _term_in(term, low)) / total


def rare_recall(query: str, hits: list[Hit]) -> float:
    """**最稀有 token** 的召回率：多少比例的命中里出现了 `distinctive_tokens()[0]`。

    这是「整体跑题」的最灵探测器。实测反例：`phase vocoder phasiness` 被 Bing 降级成
    词典页时，`phase` 到处都有（coverage 上去了），但 `phasiness` 一个都没有 ——
    rare_recall = 0.0，一眼看穿。而 `coverage` 因为 `phase` 权重相同，反而被骗。

    边界：无实词或无命中 → 0.0（没有可判的东西，按「未证实相关」处理）。

    注意它是**查询内部的静态判断**（最长的词≈最稀有的词），不看候选池。要判断
    「这批候选里到底哪个词才有区分度」，用 `pool_anchor()`——那个是**按池内文档频率**算的，
    比「最长词」准得多（实测反例见 `pool_anchor` 的 docstring）。
    """
    distinct = distinctive_tokens(query)
    if not distinct or not hits:
        return 0.0
    needle = distinct[0]
    return sum(1 for hit in hits
               if _term_in(needle, f"{hit.title} {hit.url} {hit.snippet}".lower())) / len(hits)


# ---------------------------------------------------------------- 池内锚点词
#: 锚点词候选的最小静态权重（低于它的都是 `format`/`error` 这类通用词，没资格当锚点）。
ANCHOR_MIN_WEIGHT = 0.5
#: 锚点词最多允许出现在这个比例的候选里；超过说明它在本池里不具备区分度。
ANCHOR_MAX_SHARE = 0.5
#: 候选池小于这个规模时不启用池内统计：几条结果的「文档频率」没有统计意义，
#: 而且会让 `rank_v2` 的单测（常常只喂 1~2 条）行为突变。
ANCHOR_MIN_POOL = 8
#: 锚点词至少要出现在这么多条候选里。df == 1 意味着**全池只有一条**提到它，
#: 这种「唯一命中」太脆弱，不足以拿来惩罚其余所有候选——它可能是拼写变体、
#: 被截断的摘要，或者一次巧合同名匹配。实测反例（`phase vocoder phasiness paper`）：
#: `phasiness` 的 df 只有 1/50（一个 GitHub issue），于是另外 2 条**真的在讲 phase vocoder**
#: 的候选也被当成「缺定位词」罚掉；改用 `vocoder`（df 3/50）后这 3 条一起浮上来。
ANCHOR_MIN_DF = 2


def pool_df(query: str, hits: list[Hit]) -> dict[str, int]:
    """查询实词在**这批候选**里的文档频率（有多少条候选提到了它）。

    与 `token_weights()` 的区别：那是「词本身的静态区分度」（长度/数字/通用词地板），
    这是「词在这批候选里实际稀不稀」。两者互补，缺一不可——

    实测反例（2026-11-29，`python ModuleNotFoundError No module named yaml`）：
    静态口径把 `modulenotfounderror`（19 字符）当成最独特词，可它在 88 条候选里出现
    **88 次**（每条的报错模板都一样）；真正能定位主题的 `yaml` 只出现 2 次。
    按静态口径判 `rare_recall`，这批候选等于「完全相关」，门禁放行；
    而正确答案（`No module named 'yaml'`，原始 Bing 名次第 **56**）就被压在下面。
    """
    pool = list(hits or [])
    if not pool:
        return {}
    blobs = [blob_of(hit) for hit in pool]
    return {term: sum(1 for blob in blobs if _term_in(term, blob))
            for term in tokens(query)}


def pool_anchor(query: str, hits: list[Hit]) -> tuple[str, int, int]:
    """从候选池里挑出**最有区分度的那个实词**（返回 `(词, 文档频率, 池大小)`）。

    为什么需要它（2026-11-29，用户反馈「搜索到无用内容」的根因之一）：
    Bing 对「模板化查询」（报错信息、试卷、配方、API 名）的召回**同质化**——
    88 条候选的标题几乎一样，只有模块名不同。此时候选之间唯一的信息差就是
    「有没有那个真正的定位词」，而 `rank_v2` 的分数里位置先验占 0.48，
    **原始名次第 56 的正确答案永远翻不了身**（实测：`No module named 'yaml'`
    在第 56 位，前 5 条是 `distutils`/`pyautogui`/`PySide6`/`speech_recognition` 的同类页面）。

    选法（确定性，纯统计，不学习）：
    1. 只考虑 `tokens(query)` 里的实词，静态权重 ≥ `ANCHOR_MIN_WEIGHT`（挡掉通用词）；
    2. 只考虑**池里确实出现**（`ANCHOR_MIN_DF` ≤ df ≤ `ANCHOR_MAX_SHARE × 池大小`）的词
       （df == 0 说明上游根本没召回，惩罚所有候选等于没惩罚；df == 1 的「唯一命中」
       太脆弱，见 `ANCHOR_MIN_DF`；占比过半说明它没有区分度）；
    3. 排序键 `(是否定位符, df 升序, 静态权重降序, 查询内顺序)` —— 带数字/符号的标识符
       优先，再比稀有度，再比词的硬度。

    池小于 `ANCHOR_MIN_POOL` 或没有合格词时返回 `("", 0, len(hits))`，调用方据此不施加惩罚。
    """
    pool = list(hits or [])
    if len(pool) < ANCHOR_MIN_POOL:
        return "", 0, len(pool)
    terms = tokens(query)
    if len(terms) < 2:      # 单词查询：那个词就是主题，全池都该有它，判"缺"没有意义
        return "", 0, len(pool)
    weights = token_weights(query)
    df = pool_df(query, pool)
    limit = max(1, int(len(pool) * ANCHOR_MAX_SHARE))
    best: tuple[tuple[float, float, int], str, int] | None = None
    for index, term in enumerate(terms):
        count = df.get(term, 0)
        if count < ANCHOR_MIN_DF or count > limit:
            continue
        weight = weights.get(term, 0.0)
        if weight < ANCHOR_MIN_WEIGHT:
            continue
        # 排序键三段（全部可解释）：
        # ① 带数字/符号的 token 优先（`9113`、`3.13`、`stream_reader`、`node.js`）——
        #    规范号/版本号/标识符是最硬的定位符，不会像 `size` 那样只是碰巧稀有；
        # ② 再比池内文档频率（越稀有越能区分）；
        # ③ 再比静态权重（词越"硬"越优先），最后用查询内顺序保证确定性。
        locator = 0 if any(ch.isdigit() or ch in "+#._-" for ch in term) else 1
        key = (locator, count, -round(weight, 2), index)
        if best is None or key < best[0]:
            best = (key, term, count)
    if best is None:
        return "", 0, len(pool)
    return best[1], best[2], len(pool)



# ---------------------------------------------------------------- 垃圾域名


def _domain_of(url: str) -> str:
    """URL → host（小写、去端口、去 `www.`）。允许没有 scheme（`baike.baidu.com/item/x`）。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    if "//" not in raw:
        raw = "//" + raw
    try:
        host = urllib.parse.urlsplit(raw).hostname or ""
    except ValueError:  # 畸形 URL（坏端口/坏 IPv6）不炸，当无域名处理
        return ""
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def junk_domains() -> dict[str, str]:
    """垃圾/无关域名 → 类别标签（每次返回副本，调用方改不动这张表）。

    类别见 `CATEGORIES`；当前有实测证据的是 `dictionary` / `spam` / `adult` / `edu-portal`。
    匹配是**后缀**匹配（`baike.baidu.com` 命中 `baidu.com`），最长后缀优先。
    """
    return dict(_JUNK)


def _junk_category(url: str) -> str:
    """单条 URL 的垃圾类别（不是垃圾返回空串）。"""
    host = _domain_of(url)
    if not host:
        return ""
    for exempt in _NON_JUNK_SUBDOMAINS:  # 误杀护栏优先
        if host == exempt or host.endswith("." + exempt):
            return ""
    best = ""
    for domain in _JUNK:  # 最长后缀优先：baike.baidu.com 压过 baidu.com
        if (host == domain or host.endswith("." + domain)) and len(domain) > len(best):
            best = domain
    return _JUNK[best] if best else ""


def junk_ratio(hits: list[Hit]) -> float:
    """命中里垃圾域名占比（0~1）；空列表返回 0.0。"""
    hits = list(hits or [])
    if not hits:
        return 0.0
    return sum(1 for hit in hits if _junk_category(hit.url)) / len(hits)


def _dominant_category(categories: list[str]) -> str:
    """垃圾类别里占比最高的那个（同票按 `CATEGORIES` 的严重度顺序，保证确定性）。"""
    counts: dict[str, int] = {}
    for category in categories:
        counts[category] = counts.get(category, 0) + 1
    return min(counts, key=lambda cat: (-counts[cat], CATEGORIES.index(cat)
                                        if cat in CATEGORIES else len(CATEGORIES), cat))


# ---------------------------------------------------------------- 判定


def assess(query: str, hits: list[Hit]) -> dict:
    """判定一批**同一来源/同一查询版本**的命中质量。

    返回 `{"coverage", "junk_ratio", "degenerate", "reason", "verdict",
    "distinct_domains", "n"}`。

    判定规则（顺序即优先级，逐条短路）：

    | # | 条件 | verdict | reason |
    |---|------|---------|--------|
    | 1 | `n == 0` | degenerate | `empty` |
    | 2 | 词典域占比 ≥ 0.6 且查询实词 ≥ 2 | degenerate | `dictionary-hijack` |
    | 3 | `junk_ratio >= 0.5` | degenerate | `junk:<类别>` |
    | 4 | `rare_recall == 0` 且实词 ≥ 2 | degenerate | `rare-token-miss:<词>` |
    | 5 | `coverage < 0.34` 且 `n >= 5` | degenerate | `off-topic` |
    | 6 | 前 5 条里**没有**最独特 token 且 `n >= 5` | suspect | `head-rare-miss:<词>` |
    | 7 | `0.34 <= coverage < 0.6` | suspect | `low-coverage` |
    | 8 | `distinct_domains <= 1` 且 `n >= 5` 且 `coverage < 1.0` | suspect | `single-domain` |
    | 9 | 其它 | ok | `ok` |

    规则 2/3 故意排在 4 前面：词典劫持与色情/垃圾站是**更具体**的诊断，先给具体原因。
    规则 4 的「实词 ≥ 2」是护栏：只查一个单词时（`phase` 是什么意思）命中的自然都是那一个词，
    `rare_recall` 本来就该高；真正危险的是多词查询里**最独特的那个词一个都没出现**。

    **为什么没有「`rare_recall` 偏低 → suspect」这条**：实测过，会误杀。一个 5 条结果里
    含正确 Wikipedia 答案 + 4 条正常结果的集合，因为 `phasiness` 只出现在 1/5 的摘要里
    就被判 suspect —— 而权威页面完全可以用同义表述讲清概念、不必复述那个词。
    宁可漏判（漏判只影响提示措辞），也不能把好结果标成可疑（会误导下游降级）。

    `degenerate` 恒等于 `verdict == "degenerate"`（给不爱读字符串的调用方留的布尔捷径）。
    `distinct_domains` 只数**非空**域名；全部 URL 为空时算 0。
    """
    hits = list(hits or [])
    n = len(hits)
    terms = tokens(query)
    cov = coverage(query, hits)
    categories = [category for category in (_junk_category(hit.url) for hit in hits) if category]
    junk = len(categories) / n if n else 0.0
    dictionary = sum(1 for category in categories if category == "dictionary") / n if n else 0.0
    domains = {_domain_of(hit.url) for hit in hits}
    domains.discard("")
    rare = rare_recall(query, hits)
    distinct = distinctive_tokens(query)

    if n == 0:
        verdict, reason = "degenerate", "empty"
    elif dictionary >= 0.6 and len(terms) >= 2:
        verdict, reason = "degenerate", "dictionary-hijack"
    elif junk >= 0.5:
        verdict, reason = "degenerate", "junk:" + _dominant_category(categories)
    elif len(terms) >= 2 and distinct and rare == 0.0 and n >= 3:
        verdict, reason = "degenerate", "rare-token-miss:" + distinct[0]
    elif cov < 0.34 and n >= 5:
        verdict, reason = "degenerate", "off-topic"
    elif n >= 5 and len(terms) >= 2 and distinct and rare_recall(query, hits[:5]) == 0.0:
        # 整池里能搜到那个独特词，但**前 5 条一条都没有** —— 这正是「上游排序跑题」的形态。
        # 实测反例：`zstandard frame format spec` 的前 5 条是
        # `DIN SPEC 91380（游戏元数据）`/`SCAF 漫画项目`/`VideoFrame.format`/`FORMAT(Transact-SQL)`/
        # 知乎 zstd 文，而 `zstandard` 一次都没出现在标题或 URL 里；但池子深处确实有 zstd 页面，
        # 所以 `rare_recall == 0` 抓不到。只判 `suspect` 而不判死：
        # 头部缺失是强提示，但不足以断言整池无用（可能第 6 条就是答案）。
        verdict, reason = "suspect", "head-rare-miss:" + distinct[0]
    elif 0.34 <= cov < 0.6:
        verdict, reason = "suspect", "low-coverage"
    elif len(domains) <= 1 and n >= 5 and cov < 1.0:
        verdict, reason = "suspect", "single-domain"
    else:
        verdict, reason = "ok", "ok"

    return {
        "coverage": round(cov, 4),
        "junk_ratio": round(junk, 4),
        "rare_recall": round(rare, 4),
        "degenerate": verdict == "degenerate",
        "reason": reason,
        "verdict": verdict,
        "distinct_domains": len(domains),
        "n": n,
    }


def pick_best(query: str, candidates: dict[str, list[Hit]]) -> tuple[str, list[Hit], dict]:
    """在多个源/多个改写版本的候选里挑最优，返回 `(源 key, 该源命中, 该源的 assess)`。

    排序键：`(verdict 优先级, -定位词召回, -coverage, junk_ratio, -n, key)`——先要「不退化」，
    再要「真的含有那个唯一能定位主题的词」，再要「覆盖得全」，再要「垃圾少」，
    最后才比条数；`key` 收尾只为让同分结果确定。

    **为什么第二项是定位词召回（而不是直接比 coverage）**：自救场景里两个候选集常常都能判
    `ok`，区别在于「谁真的抓到了那个词」。实测 `zstandard frame format spec`：
    marginalia 回来的是一批「格式规范」文档（`format`/`spec` 全覆盖 → coverage 1.0，
    但没一个讲 zstandard），而定位词重查（`zstandard` 单独问 PyPI/GitHub/mwmbl）回来的
    每条都含 `zstandard`（coverage 只有 0.5 左右）。按 coverage 比会把前者挑走 ——
    那正是「相关但答非所问」。把召回放在覆盖率前面，才挑得中真正切题的那一组。

    空列表的源直接忽略（"请求了但一条没回"不是候选）；全空返回 `("", [], assess(query, []))`，
    即 `verdict=degenerate / reason=empty`。
    """
    usable = [key for key, hits in (candidates or {}).items() if hits]
    if not usable:
        return "", [], assess(query, [])

    best_key, best_hits, best_report = "", [], assess(query, [])
    best_rank: tuple | None = None
    for key in usable:
        hits = list(candidates[key])
        report = assess(query, hits)
        rank = (_VERDICT_RANK[report["verdict"]], -round(rare_recall(query, hits), 2),
                -report["coverage"], report["junk_ratio"], -report["n"], key)
        if best_rank is None or rank < best_rank:
            best_rank, best_key, best_hits, best_report = rank, key, hits, report
    return best_key, best_hits, best_report


# ---------------------------------------------------------------- 查询改写


def _tidy(text: str) -> str:
    """只压缩 ASCII 空格/制表符——中文部分的字序与全角空格都原样保留。"""
    return _SPACES.sub(" ", text).strip()


def rewrite_variants(query: str, *, max_variants: int = 3) -> list[str]:
    """确定性查询改写，用来绕过上游的「首词劫持」。

    实测依据：Bing 对 `phase vocoder phasiness` 回词典页，但对去掉首词的
    `vocoder phasiness` / 把罕见词提前的 `phasiness phase vocoder` 有时能回正常页。
    所以这里只做**去词**和**换位**，绝不加词、不改中文：

    - 原查询永远在第一位；
    - 英文实词 ≥ 3 时额外给两条：① 去掉第一个实词；② 把最长（≈最罕见）的实词提到最前；
    - 变体之间大小写去重；生成出来的变体超过 `_MAX_VARIANT_CHARS` 就丢弃（原查询不受限）。

    `max_variants <= 0` 或空查询返回 `[]`；实词不足 3 个时只返回 `[原查询]`。
    """
    base = (query or "").strip()
    if not base or max_variants <= 0:
        return []

    spans: list[tuple[int, int, str]] = []
    for match in _EN_WORD.finditer(base):
        word = match.group(0).strip("-").rstrip(".-")
        if len(word) < 2 or word.lower() in EN_STOP or _PURE_NUMBER.fullmatch(word):
            continue
        spans.append((match.start(), match.end(), word))

    variants = [base]
    if len(spans) >= 3:
        first = spans[0]
        variants.append(_tidy(base[:first[0]] + base[first[1]:]))
        # 最长词 ≈ 最罕见词（不依赖语料统计，纯确定性）：同长取靠前的那个
        longest = max(spans, key=lambda span: (len(span[2]), -span[0]))
        rest = _tidy(base[:longest[0]] + base[longest[1]:])
        variants.append(_tidy(f"{base[longest[0]:longest[1]]} {rest}"))

    out: list[str] = []
    seen: set[str] = set()
    for variant in variants:
        key = variant.lower()
        if not variant or key in seen:
            continue
        if variant != base and len(variant) > _MAX_VARIANT_CHARS:
            continue
        seen.add(key)
        out.append(variant)
        if len(out) >= max_variants:
            break
    return out
