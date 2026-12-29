"""排序层：`rank_v2`（SearXNG 池内保序重排）+ `fuse`（网页与 API 候选融合）。

## rank_v2 的设计（为什么不做查询改写）

实测把长句拆成关键词/引号短语后 hit@3 从 58% 掉到 25% —— Bing 自己的排序是有信息的，
所以**只重排、不改写**。分数 = 惩罚 × (0.34 域名先验 + 0.48 位置先验 + 0.18 词覆盖)；
代码托管的仓库根乘 0.35（标题塞满关键词但没有答案，是最典型的坏结果）。

惩罚项里唯一需要细看的 `low-cov`（乘 0.80，专治「Download Python | Python.org」这类导航页）：
判据是**等权覆盖 < 0.34 且 加权覆盖 < 0.34**，两个都低才罚。只用一个的话，会误杀
「只命中 `zstandard`、漏掉 `format`/`spec`」的正确页面（等权 0.25，加权 0.50）。

## fuse 的设计

API 结果自带"精度信号"（采纳答案、issue 状态、文档属性），网页结果自带引擎排序。
两边的分数**不同量纲**，所以：

- 网页：直接用 `rank_v2` 的分数（0~1）；
- API：`score = weight × (0.62 × 源内名次分 + 0.38 × 源自带质量分) × 贴合度因子`；
  `weight` 来自 `apis.ENGINES`（StackExchange/MDN/MS Learn 1.0，GitHub 0.92，npm/crates 0.8，arXiv 0.6）；
  贴合度因子 = `0.35 + 0.65 × 加权覆盖率`（下限 0.35 是为了给同义表述留活路，但绝不给满分，
  否则「源内第一名」就等于「答案」——实测 MDN 的 Accessibility 页就这么占过 useEffect 查询的头名）。

同一 URL 两边都出现时合并引擎标签并给 0.04 共识加成——这是"两个独立来源指向同一页"的弱证据。
最后做两件事防退化：① 每注册域最多 `per_host` 条；② 前 5 名里 API 占比不超过 `max_api_share`
（默认 70%），保证不会因为 API 抖动而丢掉整个网页面。
"""

from __future__ import annotations

from .apis import ENGINES
from .degrade import (blob_of, coverage_with_weights, has_term, junk_domains, pool_anchor,
                      token_weights, weighted_coverage)
from .hit import (NOISE_HOSTS, Hit, coverage, informative, is_homepage, is_index_page,
                  is_repo_root, prior_of, topic_key)

#: 直连 API 的标签集合（用来判断一条结果来自哪一边）
API_LABELS = frozenset(ENGINES)

#: 垃圾/词典域名的排序惩罚（乘性）。0.25 而不是直接删除：
#: 用户**确实**可能就是要查单词释义，删掉会让「phase 是什么意思」这种正常需求消失；
#: 乘 0.25 只是保证它进不了前几名，一旦候选池里全是这类页面，它们仍然会被返回
#: （此时由 `degrade.assess()` 判 `dictionary-hijack` 并在外层如实降级）。
#:
#: 为什么必须加：2026-11-22 实测 Bing 对本机 IP 已降级，问
#: `phase vocoder phasiness` 的前 10 条里 8 条是
#: global.bing.com/dict + dictionary.cambridge.org + merriam-webster + iciba + baike，
#: 而我们的融合层当时把它们**排到了第 1 和第 3**——上游在骗人，排序层不能再帮着放大。
JUNK_PENALTY = 0.25

#: 社区策展索引的加分（加性）。mwmbl 是人工/社区筛过的小索引、HN 是社区投票，
#: 它们的「源内名次」比商业引擎的 SEO 名次可信得多。
#: 实测 `webassembly tail call proposal`：mwmbl 第 2 名是 `v8.dev/blog/wasm-tail-call`
#: （正中靶心），而 bing 给的是 webassembly.org 首页和 CSDN 泛讲文。
CURATED_BOOST = 0.10
CURATED_ENGINES = frozenset({"mwmbl", "hackernews"})


def _junk_of(hit: Hit) -> str:
    """这条结果是否落在垃圾/词典域名表里，返回类别标签（空串=不是垃圾）。"""
    names = {hit.host, hit.registrable} - {"", None}
    for name in names:
        low = str(name).lower()
        for domain, category in junk_domains().items():
            if low == domain or low.endswith("." + domain):
                return category
    return ""

#: 技术词 → 该主题的**官方文档域名**。命中就给权威加权。
#:
#: 为什么需要这一步：官方 API（StackOverflow）的答案天然分高，会把「一手文档」挤到第 4 名以后。
#: 实测 `react useEffect cleanup function` 与 `searxng json api format` 就是这样从命中退化成未命中：
#: 用户问「怎么用」，正确的第一落点是官方文档，SO 是二手补充。加权威加权等于把
#: 「一手文档优先」这条检索纪律写进排序，而不是靠模型自己挑。
_TECH_DOCS: dict[str, tuple[str, ...]] = {
    "react": ("react.dev", "legacy.reactjs.org"),
    "vue": ("vuejs.org", "cn.vuejs.org"),
    "svelte": ("svelte.dev",),
    "angular": ("angular.dev", "angular.io"),
    "python": ("docs.python.org",),
    "asyncio": ("docs.python.org",),
    "numpy": ("numpy.org",),
    "pandas": ("pandas.pydata.org",),
    "django": ("docs.djangoproject.com",),
    "fastapi": ("fastapi.tiangolo.com",),
    "flask": ("flask.palletsprojects.com",),
    "pytest": ("docs.pytest.org",),
    "zstd": ("datatracker.ietf.org", "facebook.github.io", "docs.python.org"),
    "zstandard": ("datatracker.ietf.org", "facebook.github.io", "docs.python.org",
                  "github.com/facebook/zstd"),
    "rust": ("doc.rust-lang.org", "rust-lang.github.io"),
    "cargo": ("doc.rust-lang.org",),
    "docker": ("docs.docker.com",),
    "nginx": ("nginx.org", "docs.nginx.com"),
    "sqlite": ("sqlite.org",),
    "mysql": ("dev.mysql.com",),
    "postgres": ("postgresql.org",),
    "postgresql": ("postgresql.org",),
    "git": ("git-scm.com",),
    "powershell": ("learn.microsoft.com",),
    "dotnet": ("learn.microsoft.com",),
    "typescript": ("typescriptlang.org",),
    "node": ("nodejs.org",),
    "javascript": ("developer.mozilla.org",),
    "css": ("developer.mozilla.org",),
    "html": ("developer.mozilla.org",),
    "searxng": ("docs.searxng.org", "searxng.github.io"),
    "windows": ("learn.microsoft.com",),
    "azure": ("learn.microsoft.com",),
    # ---- 前端/JS 工具链 ----
    "webpack": ("webpack.js.org",),
    "vite": ("vitejs.dev", "cn.vitejs.dev"),
    "babel": ("babeljs.io",),
    "eslint": ("eslint.org",),
    "jest": ("jestjs.io",),
    "vitest": ("vitest.dev",),
    "nextjs": ("nextjs.org",),
    "nuxt": ("nuxt.com",),
    "express": ("expressjs.com",),
    "deno": ("docs.deno.com",),
    "bun": ("bun.sh",),
    "tailwind": ("tailwindcss.com",),
    "redux": ("redux.js.org",),
    # ---- JVM / 构建 ----
    "java": ("docs.oracle.com",),
    "spring": ("docs.spring.io", "spring.io"),
    "gradle": ("docs.gradle.org",),
    "maven": ("maven.apache.org",),
    "kotlin": ("kotlinlang.org",),
    "android": ("developer.android.com",),
    "scala": ("docs.scala-lang.org",),
    # ---- 云原生 / 基础设施 ----
    "kubernetes": ("kubernetes.io",),
    "k8s": ("kubernetes.io",),
    "kubectl": ("kubernetes.io",),
    "helm": ("helm.sh",),
    "terraform": ("developer.hashicorp.com",),
    "ansible": ("docs.ansible.com",),
    "dockerfile": ("docs.docker.com",),
    "redis": ("redis.io",),
    "mongodb": ("mongodb.com",),
    "elasticsearch": ("elastic.co",),
    "kafka": ("kafka.apache.org",),
    "rabbitmq": ("rabbitmq.com",),
    "grpc": ("grpc.io",),
    "nginx": ("nginx.org", "docs.nginx.com"),
    "aws": ("docs.aws.amazon.com",),
    "gcp": ("cloud.google.com",),
    "gitlab": ("docs.gitlab.com",),
    # ---- 其他语言 ----
    "csharp": ("learn.microsoft.com",),
    "swift": ("swift.org", "developer.apple.com"),
    "flutter": ("docs.flutter.dev",),
    "dart": ("dart.dev",),
    "ruby": ("ruby-doc.org",),
    "rails": ("guides.rubyonrails.org",),
    "php": ("php.net",),
    "laravel": ("laravel.com",),
    "cpp": ("cppreference.com",),
    "cmake": ("cmake.org",),
    # ---- 规范 / 标准 / ABI ----
    # 问「规范怎么写」时正确落点是规范本身，不是问答站转述。
    # 缺了这几条，authority_hosts() 对 RFC/ABI/文件格式类问题返回空集，
    # 「一手文档优先」这条纪律在这些查询上等于没打开（实测 spec 组 hit@3 反低于裸 SearXNG）。
    "rfc": ("rfc-editor.org", "datatracker.ietf.org"),
    "whatwg": ("url.spec.whatwg.org", "html.spec.whatwg.org", "whatwg.org"),
    "ecmascript": ("tc39.es", "262.ecma-international.org"),
    "pep": ("peps.python.org",),
    "binutils": ("sourceware.org",),
    "elf": ("refspecs.linuxfoundation.org", "sourceware.org"),
    "apk": ("source.android.com", "developer.android.com"),
    "posix": ("pubs.opengroup.org",),
    "wasm": ("webassembly.org",),
    "protobuf": ("protobuf.dev",),
    "graphql": ("graphql.org",),
}

#: 官方文档加权幅度。取 0.22 而不是更小的值，是为了**抵消 low-cov 惩罚**：
#: 官方文档的标题往往是「Quick Start」「useEffect」这种短语，天然不含用户的整句提问，
#: 于是覆盖率低、被乘 0.80；不补回来，一手文档永远打不过标题塞满关键词的二手教程。
AUTHORITY_BOOST = 0.22

#: API 结果的相关性下界：`score × (FLOOR + (1-FLOOR) × coverage)`。
#: 下限太高 → 「Accessibility in React」这种低相关页仍能靠源内第一名占头名；
#: 太低 → 标题不含查询词但确实正确的页（如 GitHub issue 的标题写法）被压出前五。
#: 0.70 是实测折中：MRR 从 0.85 升到 0.92 的同时，前五召回不退化。
API_RELEVANCE_FLOOR = 0.70

#: 同站衰减：同一注册域的第 2、3 条依次扣分。
#: 实测 `react useEffect cleanup function`：MDN 的 React 教程连占 top1-3（还带网页/API 共识加成），
#: 把官方 react.dev 挤到第 4。一个站点包揽前几名本身就是退化信号，不管这站多权威。
SITE_DECAY = 0.06

#: 同一份文档的**多语言/多版本变体**的逐层乘性衰减。
#:
#: 实测（2026-11-29）：查 `python asyncio create_task documentation`，Bing 前 32 条里有 6 条
#: 是同一个 `library/asyncio.html`（`/3.12/`、`/fr/3.8/`、`/fr/3.9/`、`/fr/3/`、`/ja/3.8/`、`/3.8/`）。
#: 它们靠 1.0 的域名先验 + 靠前名次霸占 3 个席位，把真正讲 `create_task` 的 4 条
#: （StackOverflow ×3、Wikipedia）压到第 21 名以后。用户只需要看**一份**文档。
#: 0.82 的强度选择：第 2 个变体大约掉 0.13 分，刚好让位给高先验的问答页，
#: 但不会把「同一份文档的另一语言版本」直接判死（有人确实要看中文版）。
VARIANT_DECAY = 0.82

#: 「缺定位词」的乘性惩罚。定位词由 `degrade.pool_anchor()` 从**候选池**里算出来
#:
#: 为什么必须有这一条（2026-11-29，用户反馈「搜索到无用内容」的根因）：
#: 对**模板化查询**（报错信息、试卷、配方、API 名），Bing 召回的同质化极其严重——
#: 88 条候选标题几乎一模一样，只有模块名不同。`rank_v2` 的分数里位置先验占 0.48，
#: 于是「原始名次」直接决定一切：`python ModuleNotFoundError No module named yaml`
#: 的正确答案在**原始第 56 位**，前 5 条全是 `distutils` / `pyautogui` / `PySide6`
#: 的同模板页面（每条都含 `python`+`modulenotfounderror`，cov 高达 0.63）。
#: 只有「缺了唯一能定位主题的那个词就重罚」才压得住这类同质竞争。
#:
#: 0.55 是实测折中（见 `data/audit_search_quality.py` 的 before/after）：
#: 太小（0.3）会把「标题不含定位词但正文讲了它」的正当页面也压死；
#: 太大（0.8）压不过位置先验的差距（第 1 名与第 56 名的 pos 差 0.48×0.8≈0.38）。
RARE_MISS_PENALTY = 0.55


def _word_in(word: str, text: str) -> bool:
    """ASCII 词边界匹配（避免 `rust` 命中 `trust`，`node` 命中 `anode`）。

    边界判定**不能用 `isalnum()`**（2026-11-29 修）：汉字的 `isalnum()` 也是 `True`，
    于是「英文词紧邻中文」就永远不命中。实测后果（查询 `Vue3 响应式原理 Proxy 依赖收集`）：
    `_word_in("vue", ...)` 因 `vue` 后面是 `3`、`proxy` 后面是 `到` 而返回 False →
    `authority_hosts()` 认不出这是 Vue 问题 → 官方文档加权（`AUTHORITY_BOOST`）
    对「Vue3」这种最常见的写法**从来没生效过**。

    三条规则（与 `degrade._blocks` 同一口径）：
    - ASCII 字母/下划线紧邻 → 打断（`rust` 不命中 `trust`、`node` 不命中 `nodejs`）；
    - 汉字紧邻 → 不打断（中文没有空格：`Proxy到依赖收集` 里的 `proxy` 是完整词）；
    - 数字紧邻 → 只有词本身那一端也是数字才打断（`350` 不命中 `3500`、`vue` 命中 `vue3`）。
    """
    start = 0
    first, last = word[0], word[-1]
    while True:
        index = text.find(word, start)
        if index < 0:
            return False
        before = text[index - 1] if index else ""
        after_index = index + len(word)
        after = text[after_index] if after_index < len(text) else ""
        if not _blocks(before, first) and not _blocks(after, last):
            return True
        start = index + 1


def _blocks(neighbour: str, term_edge: str) -> bool:
    """相邻字符是否打断这个词的匹配（`_word_in` 的判定体）。"""
    if not neighbour:
        return False
    if neighbour.isascii() and (neighbour.isalpha() or neighbour == "_"):
        return True
    if neighbour.isascii() and neighbour.isdigit():
        return term_edge.isdigit()
    return False


def authority_hosts(question: str) -> set[str]:
    """从问题里推断「该去哪个官方文档站」。没有命中就返回空集合。"""
    low = (question or "").lower()
    hosts: set[str] = set()
    for word, domains in _TECH_DOCS.items():
        if _word_in(word, low):
            hosts.update(domains)
    return hosts


def _is_authority(hit: Hit, hosts: set[str]) -> bool:
    if not hosts:
        return False
    names = {hit.host, hit.registrable} - {"", None}
    for name in names:
        for domain in hosts:
            if name == domain or str(name).endswith("." + domain):
                return True
    return False


def _is_api(hit: Hit) -> bool:
    return bool(hit.engines & API_LABELS)


def rank_v2(primary: list[Hit], secondary: list[Hit], question: str, *,
            per_host: int = 3, anchor: str | None = None) -> list[Hit]:
    """保序重排：位置先验为主，域名先验纠偏，仓库根下沉，缺定位词重罚。

    `anchor` 是「定位词」：给了就用它做缺失惩罚，没给（`None`）就自己从本次候选池里
    用 `degrade.pool_anchor()` 算一个。`fuse()` 会把它自己算好的锚点传进来，
    保证「网页腿」与「API/权威腿」用的是**同一个**定位词，而不是各算各的。
    """
    terms = informative(question)
    # 加权覆盖率只用来**放宽** low-cov 惩罚，不参与打分：
    # 分母带权之后 `zstandard` 一条能顶 `format`+`spec` 三条，于是「只命中定位词、
    # 没命中通用词」的正确页面不会被当成导航页压掉（实测 `zstandard frame format spec`）。
    weights = token_weights(question)

    def _wcov(text: str) -> float:
        return coverage_with_weights(weights, text)

    merged: dict[str, Hit] = {}
    position: dict[str, float] = {}
    total = max(1, len(primary))
    for index, hit in enumerate(primary):
        if not hit.host or hit.host.endswith(NOISE_HOSTS):
            continue
        if hit.key in merged:
            merged[hit.key].engines |= hit.engines
            continue
        merged[hit.key] = hit
        position[hit.key] = 1.0 - (index / total)
    for index, hit in enumerate(secondary):
        if not hit.host or hit.host.endswith(NOISE_HOSTS):
            continue
        if hit.key in merged:
            merged[hit.key].engines |= hit.engines
            continue
        merged[hit.key] = hit
        position[hit.key] = 0.35 * (1.0 - (index / max(1, len(secondary))))

    # 定位词：调用方没给就按本池的文档频率自己算（`pool_anchor` 有最小池/占比护栏）
    if anchor is None:
        anchor = pool_anchor(question, list(merged.values()))[0]

    for key, hit in merged.items():
        prior = prior_of(hit.host)
        cov = 0.6 * coverage(terms, hit.title) + 0.4 * coverage(terms, hit.snippet)
        wcov = 0.6 * _wcov(hit.title) + 0.4 * _wcov(hit.snippet)
        junk = _junk_of(hit)
        if junk:
            # 垃圾/词典域排在**所有**惩罚之前判定：这些页面往往标题里塞满查询词
            # （`PHASE中文 (简体)翻译：剑桥词典` 就命中 `phase`），cov 不低、位置也可能靠前，
            # 只有专门压它才压得住。
            penalty, tag = JUNK_PENALTY, f" junk:{junk}"
        elif is_repo_root(hit):
            penalty, tag = 0.35, " repo-root"
        elif is_homepage(hit):
            penalty, tag = 0.55, " homepage"
        elif terms and cov < 0.34 and wcov < 0.34:
            # 相关性下限：5 个实词只命中 1 个的页面通常是导航页/泛化词条。
            # 实测坏结果：问 `python zstandard stream_reader multi frame`，
            # 「Download Python | Python.org」靠域名先验+位置先验挤掉真正答案。
            #
            # 两个覆盖率**同时**低于 0.34 才罚（AND 而不是 OR）：等权覆盖率低可能是
            # 「漏了通用词」，那不代表跑题。实测 `zstandard frame format spec`：
            # 只讲 zstd 的页面等权覆盖只有 1/4=0.25（漏 `format`/`spec`），
            # 加权覆盖却有 1.0/2.0=0.50（命中唯一的定位词）—— 这种页面必须留住。
            # 而真正的导航页两种覆盖率都低（`Download Python` 等权 0.20 / 加权 0.19）。
            penalty, tag = 0.80, " low-cov"
            if is_index_page(hit):
                # **章节/语言/版本索引页再压一档**：它连"内容页"都不是，只是个入口。
                # 实测坏排序（2026-11-23）：`python zstandard stream_reader multi frame` 时
                # Bing 第 1 名是 `docs.python.org/zh-cn/`（Python 文档的语言索引页），
                # 两种覆盖率都低却靠位置先验满分压过 PyPI 的 zstandard 包页。
                # 注意这个改写**必须挂在本分支里**（索引页 + 双低覆盖）：查询本身就在找入口时
                # （`python documentation` → `docs.python.org/3/`，cov=1.0）不能罚，
                # 否则会把正确答案压下去（`test_search_all_merges_three_legs` 就是这么抓出来的）。
                penalty, tag = 0.40, " index-page/low-cov"
        else:
            penalty, tag = 1.0, ""
        hit.score = penalty * (0.34 * prior + 0.48 * position[key] + 0.18 * cov)
        # 缺定位词：与上面那串惩罚**独立相乘**（不是 elif 分支），因为它治的是另一类病
        # ——上面治「导航页/垃圾页/仓库根」，这里治「同模板但换了模块名的近邻页」。
        if anchor and not has_term(anchor, blob_of(hit)):
            hit.score *= RARE_MISS_PENALTY
            tag += f" rare-miss:{anchor}"
        hit.why = f"prior={prior:.2f} pos={position[key]:.2f} cov={cov:.2f}{tag}"

    ordered = sorted(merged.values(), key=lambda h: (-h.score, h.host, h.url))
    out: list[Hit] = []
    budget: dict[str, int] = {}
    for hit in ordered:
        used = budget.get(hit.registrable, 0)
        if used >= per_host:
            continue
        budget[hit.registrable] = used + 1
        out.append(hit)
    return out


def _api_score(hit: Hit, index: int, total: int, question: str = "") -> float:
    """API 候选的融合分：源权重 × (源内名次 + 源自带质量) × **与问题的贴合度**。

    第三项是这一层原先缺的：源权重和源内名次只说明「这个源觉得它排第几」，
    不说明「它是否在讲用户问的东西」。实测 `react useEffect cleanup function`：
    MDN 引擎把「Accessibility in React」排在自己第一名，于是拿满分 1.0 并占据头名，
    而这条页面的标题里只有 `react` 一个词命中 —— 它根本没讲 useEffect cleanup。

    **贴合度用加权覆盖率**（`degrade.weighted_coverage`）而不是等权覆盖率：
    等权会被通用词骗。实测反例：`zstandard frame format spec` 里 Crossref 的
    `DIN SPEC 91380 Serious Games Metadata Format` 靠标题里的 `SPEC` / `Format`
    拿到等权覆盖 0.50，稳压真正讲 zstd 的页面坐头名 —— 而唯一的定位词
    `zstandard` 一次都没出现。加权后它只剩 0.15，两种覆盖率下这条的排序是反的。
    """
    label = next((name for name in hit.engines if name in ENGINES), "")
    weight = ENGINES[label].weight if label else 0.7
    rank_score = 1.0 - (index / max(1, total))
    base = weight * (0.62 * rank_score + 0.38 * max(0.0, min(1.0, hit.quality)))
    if not question:
        return base
    cov = (0.6 * weighted_coverage(question, hit.title)
           + 0.4 * weighted_coverage(question, hit.snippet))
    # 下限不是 0：完全没命中查询词的 API 结果可能是同义表述；但也不能满分，
    # 否则「源内第一名」就等于「答案」（实测 MDN 的 Accessibility 页就是这样占住头名）。
    return base * (API_RELEVANCE_FLOOR + (1.0 - API_RELEVANCE_FLOOR) * cov)


def fuse(web_primary: list[Hit], web_secondary: list[Hit], api_hits: list[Hit],
         question: str, *, limit: int = 8, per_host: int = 3,
         max_api_share: float = 0.7, authority_hits: list[Hit] | None = None,
         trusted_hits: list[Hit] | None = None) -> list[Hit]:
    """网页（含多路 SearXNG）、直连引擎、API 候选融合成一个有序列表。

    `trusted_hits` 是「自带可靠排序、但不是权威规范站」的独立引擎结果
    （mwmbl 社区索引 / sogou 移动版 / marginalia）。它们的位置先验取 0.75：
    比主路网搜（1.0）低，因为它们单页条数少、覆盖窄；但比辅路（0.35）高得多，
    因为主路 Bing 已降级（见 `searx.py` 模块头），它的名次本身不再值得信任。
    """
    terms = tuple(informative(question))
    # 定位词只算**一次**，网页/权威/可信/API 四条腿共用：四条腿的候选会一起参与排序，
    # 各算各的会让同一个词在不同腿里有不同折扣，融合出来的次序不可解释。
    # 统计池取「所有进过融合的候选」，**按 URL 去重**——主路与辅路常常返回同一批页面，
    # 不去重会让「文档频率」把同一页数两遍（`pool_anchor` 的最小池规模判断也会虚高）。
    seen_keys: set[str] = set()
    everything: list[Hit] = []
    for hit in (list(web_primary) + list(web_secondary) + list(authority_hits or [])
                + list(trusted_hits or []) + list(api_hits)):
        if hit.key in seen_keys:
            continue
        seen_keys.add(hit.key)
        everything.append(hit)
    anchor = pool_anchor(question, everything)[0]
    web = rank_v2(web_primary, web_secondary, question, per_host=max(6, per_host),
                  anchor=anchor)
    for hit in web:
        hit.why = "web " + hit.why

    # 权威站定向召回腿：这些候选来自 `site:<权威站>` 查询，能出现在这里本身就说明
    # 「引擎在被限定的官方站里找到了相关内容」，所以给高名次先验（0.9），不按腿内下标压到低位。
    # 这一层补的是**召回**而不是排序：实测问 RFC 9113 / APK v2 签名块格式时，
    # 普通查询的候选池里连一条规范站都没有，重排再怎么调都排不出来。
    if authority_hits:
        total = max(1, len(authority_hits))
        seen = {hit.key for hit in web}
        for index, hit in enumerate(authority_hits):
            if not hit.host or hit.host.endswith(NOISE_HOSTS) or hit.key in seen:
                continue
            prior = prior_of(hit.host)
            cov = 0.6 * coverage(terms, hit.title) + 0.4 * coverage(terms, hit.snippet)
            pos = 0.9 * (1.0 - index / total)
            hit.score = 0.34 * prior + 0.48 * pos + 0.18 * cov
            hit.why = f"web authority prior={prior:.2f} pos={pos:.2f} cov={cov:.2f}"
            if anchor and not has_term(anchor, blob_of(hit)):
                hit.score *= RARE_MISS_PENALTY
                hit.why += f" rare-miss:{anchor}"
            web.append(hit)
            seen.add(hit.key)

    # 可信第三方引擎腿（mwmbl / sogou 移动版 / marginalia）：位置先验 0.75。
    # 这一层补的同样是**召回**：主路 Bing 已降级，它对中文技术问题和长英文问题的
    # 召回都是零，而这三条腿在实测里能给出正确页面（v8.dev/blog/wasm-tail-call、
    # 相位声码器正典论文、Wikipedia 镜像）。
    if trusted_hits:
        total = max(1, len(trusted_hits))
        seen = {hit.key for hit in web}
        for index, hit in enumerate(trusted_hits):
            if hit.key in seen:
                for existing in web:
                    if existing.key == hit.key:
                        existing.engines |= hit.engines
                        break
                continue
            if not hit.host or hit.host.endswith(NOISE_HOSTS):
                continue
            prior = prior_of(hit.host)
            cov = 0.6 * coverage(terms, hit.title) + 0.4 * coverage(terms, hit.snippet)
            pos = 0.75 * (1.0 - index / total)
            hit.score = 0.34 * prior + 0.48 * pos + 0.18 * cov
            hit.why = f"web trusted prior={prior:.2f} pos={pos:.2f} cov={cov:.2f}"
            if anchor and not has_term(anchor, blob_of(hit)):
                hit.score *= RARE_MISS_PENALTY
                hit.why += f" rare-miss:{anchor}"
            web.append(hit)
            seen.add(hit.key)

    api_total = max(1, len(api_hits))    # 名次必须**按源内**归一，不能用跨源全局下标。
    # 反例（实测）：`zstd python compress stream_reader example` 里 PyPI 只回 1 条，
    # 它在 PyPI 自己那里是第 1 名，但按全局下标算成「全体第 6 名」，
    # rank_score=0.167 → 综合分 0.33，正确包主页被压到第 10。
    # 每个源各说各的排名，融合层要比较的是「该源有多确信」，不是「它排在我的列表第几位」。
    engine_total: dict[str, int] = {}
    for hit in api_hits:
        label = next((name for name in hit.engines if name in ENGINES), "api")
        engine_total[label] = engine_total.get(label, 0) + 1
    engine_seq: dict[str, int] = {}
    merged: dict[str, Hit] = {}
    for hit in web:
        merged[hit.key] = hit
    for hit in api_hits:
        if not hit.host or hit.host.endswith(NOISE_HOSTS):
            continue
        label = next((name for name in hit.engines if name in ENGINES), "api")
        seq = engine_seq.get(label, 0)
        engine_seq[label] = seq + 1
        score = _api_score(hit, seq, engine_total[label], question)
        # API 侧同样要过定位词关：`doi.org` 的 `Docker High-Level Overview` 这类
        # 论文元数据只是碰上了主题词，缺定位词时不该混进前几名。
        if anchor and not has_term(anchor, blob_of(hit)):
            score *= RARE_MISS_PENALTY
        label = next((name for name in hit.engines if name in ENGINES), "api")
        if hit.key in merged:
            existing = merged[hit.key]
            existing.engines |= hit.engines
            if score > existing.score:
                existing.score = min(1.0, score + 0.04)
                existing.why = f"api[{label}] +web 共识"
            else:
                existing.score = min(1.0, existing.score + 0.04)
                existing.why = existing.why + f" +api[{label}] 共识"
            continue
        hit.score = score
        hit.why = (f"api[{label}] rank={1.0 - seq / max(1, engine_total[label]):.2f}"
                   f" q={hit.quality:.2f}")
        if anchor and not has_term(anchor, blob_of(hit)):
            hit.why += f" rare-miss:{anchor}"
        merged[hit.key] = hit

    # 排序分与展示分分离：展示分夹在 0~1（好读），排序用一个**不封顶**的分。
    # 为什么必须分离：加分与衰减叠加后再 min(1.0) 会压平出一堆并列，
    # 并列只能靠 (host, url) 字典序破平 —— 实测 `react useEffect cleanup function` 里
    # MDN 和 react.dev 都被压到 1.0，而 developer.mozilla.org < react.dev，
    # 于是二手教程排在一手文档前面。封顶只该影响"显示多高分"，不该影响先后。
    sort_score: dict[str, float] = {hit.key: hit.score for hit in merged.values()}

    # 网页侧已经在 rank_v2 里乘过 JUNK_PENALTY，但**直连 API 的候选没走那道乘法**
    # （它们用 _api_score 自己算分）。这里只补 API 侧，避免同一惩罚乘两次。
    for hit in merged.values():
        if _is_api(hit):
            junk = _junk_of(hit)
            if junk:
                sort_score[hit.key] = sort_score[hit.key] * JUNK_PENALTY
                hit.why = hit.why + f" junk:{junk}"

    # 社区策展索引加分：mwmbl 是人工/社区筛过的小索引、HN 是社区投票，
    # 「源内名次」比商业引擎的 SEO 名次可信得多（实测 v8.dev/blog/wasm-tail-call）。
    for hit in merged.values():
        if hit.engines & CURATED_ENGINES:
            sort_score[hit.key] += CURATED_BOOST
            hit.why = hit.why + " +策展索引"

    # 一手文档优先：问题指向某个技术栈时，该栈的官方文档站加分。
    auth_hosts = authority_hosts(question)
    if auth_hosts:
        for hit in merged.values():
            if _is_authority(hit, auth_hosts):
                sort_score[hit.key] += AUTHORITY_BOOST
                hit.why = hit.why + " +官方文档"

    # 同站衰减：一个站点包揽前几名是退化信号（哪怕这站本身很权威），
    # 让位给不同来源，才有机会把一手文档/官方仓库排上来。
    by_site: dict[str, list[Hit]] = {}
    for hit in merged.values():
        by_site.setdefault(hit.registrable or hit.host, []).append(hit)
    for group in by_site.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda h: (-sort_score[h.key], h.host, h.url))
        for depth in range(1, len(group)):
            penalty = SITE_DECAY * depth
            sort_score[group[depth].key] = max(0.0, sort_score[group[depth].key] - penalty)
            group[depth].why = group[depth].why + f" 同站-{penalty:.2f}"

    # 同一份文档的多语言/多版本变体：只让最强的那份保持原分，其余逐层乘 `VARIANT_DECAY`。
    # 必须在**所有网页腿合并之后**（含 authority / trusted）才做：`rank_v2` 只看见主路+辅路，
    # 而实测那条漏网的变体正是从 trusted 腿进来的（`docs.python.org/fr/3/library/asyncio.html`），
    # 在 rank_v2 里罚不到它。
    by_topic: dict[str, list[Hit]] = {}
    for hit in merged.values():
        if _is_api(hit):
            continue                      # API 结果的 URL 语义不同（issue/包页），不参与文档成组
        by_topic.setdefault(topic_key(hit.url), []).append(hit)
    for group in by_topic.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda h: (-sort_score[h.key], h.host, h.url))
        for depth in range(1, len(group)):
            factor = VARIANT_DECAY ** depth
            sort_score[group[depth].key] *= factor
            group[depth].why += f" 同页变体-{depth}"

    ordered = sorted(merged.values(), key=lambda h: (-sort_score[h.key], h.host, h.url))
    for hit in ordered:  # 展示分回到 0~1
        hit.score = round(min(1.0, sort_score[hit.key]), 4)

    # 前段 API 配额：防止单一来源抖动时整个结果面失守
    head = min(5, len(ordered))
    api_in_head = [i for i in range(head) if _is_api(ordered[i])]
    allowed = max(1, int(head * max_api_share))
    displaced: list[Hit] = []
    if len(api_in_head) > allowed:
        for index in reversed(api_in_head[allowed:]):
            displaced.append(ordered.pop(index))
    ordered.extend(displaced)

    out: list[Hit] = []
    budget: dict[str, int] = {}
    for hit in ordered:
        used = budget.get(hit.registrable, 0)
        if used >= per_host:
            continue
        budget[hit.registrable] = used + 1
        out.append(hit)
        if len(out) >= limit:
            break
    return out
