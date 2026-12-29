"""`dah.search` —— 本地联网检索质量层（多引擎联邦融合 + 确定性规范解析 + 质量门禁）。

## 一句话架构（2026-11-22 重建）

    问题 ─┬─ SearXNG general（bing + mwmbl）              ┐
          ├─ SearXNG it（mdn / microsoft learn / hackernews）│
          ├─ 直连引擎 mwmbl（社区索引，快）                  ├─ 并发抓 ─→ 质量门禁
          ├─ 直连引擎 sogou 移动版（仅中文查询）              │            │
          ├─ 官方 API（crossref / ghrepos / hn / …）         │            ├─ 判退化
          └─ 规范解析器（编号→URL；IETF 标题检索）           ┘            │
                                                                         └─ 退化/头部缺词 →
                                                                            ① 改写查询问策展引擎
                                                                            ② 定位词重查名字索引源

所有腿**并发**（线程池），总延迟 ≈ 最慢那条，而不是相加。

## 为什么不再是「一路 Bing 打天下」

2026-11-22 实测：本机 Bing 已降级 —— 对 `zstandard frame format spec` 返回智慧树网/在线骰子站，
对 `webassembly tail call proposal` 返回短剧站，对 `phase vocoder phasiness` 返回词典释义页
（且与只搜 `phase` 结果完全相同）。代理不通、Baidu/Sogou 桌面版/360/Yandex 全封或 CAPTCHA，
Wikipedia/DDG/archive.org 被墙。所以可用的召回面必须**按引擎逐条实测**，而不是假设「大引擎=可用」。

## 质量门禁

`degrade.assess()` 用「实词覆盖率 + 最稀有 token 召回 + 垃圾域名比例」判定整池是否跑题；
判死或「头部缺定位词」时触发两级自救（`rescue`），并把结论写进 `degraded` 字段：

1. **改写自救**（只在判死时）：把查询去掉首词/把罕见词提前，只问策展引擎（mwmbl/marginalia）；
2. **定位词自救**（判死或 `head-rare-miss`）：拿门禁点名的那一个定位词，重查**按名字索引**的源
   （官方 API + mwmbl）。实测依据：整句 `zstandard frame format spec` 问 GitHub 仓库搜索回来的是
   `zazaly/SCAF`（无关的漫画格式项目），只问 `zstandard` 才回来 `facebook/zstd`。

**宁可如实说“这批结果可能跑题”，也不把垃圾当答案交出去。**

## 总预算（deadline）：给调用方一个确定的等待上限

总延迟 ≈ **最慢那条腿**，而"最慢的是谁"每次都不一样。2026-11-23 用
`data/probe_leg_breakdown.py` 在真实编排里逐腿计时（同一批查询）：

| 查询 | 总耗时 | 最慢腿 | 耗时 |
|---|---|---|---|
| `RFC 9113 HTTP/2 header compression` | 4307ms | searx.general | 4300ms |
| `webassembly tail call proposal` | 5950ms | IETF 标题检索 | 5945ms |
| `Vue3 响应式原理 Proxy 依赖收集` | 3641ms | 官方 API | 3635ms |
| `python zstandard stream_reader multi frame` | 2008ms | mwmbl | 2004ms |

所以**逐腿调超时只是把问题挪个位置**：真正的杠杆是「主路总预算 + 自救也吃同一笔预算」。
`SEARCH_DEADLINE_MS`（默认 9000，可用 `DAH_SEARCH_DEADLINE_MS` 改）到点后：

- 只收**已完成**的腿，没回来的腿写进 `errors`（`deadline：主路 … 预算内未返回`），
  并在 payload 里报 `deadline_ms` / `overdue` —— 被截断的检索**必须能被看见**；
- 自救也按剩余预算决定跑不跑：剩余 <1.5s 不做定位词重查、<4s 不做改写重查，
  跳过的理由写进 `rescue.skipped`。

一个容易踩的坑（实测踩过）：不能用标准 `with ThreadPoolExecutor(...)`——它退出时
`shutdown(wait=True)` 会等所有线程，把"到点返回"重新变回"等最慢的腿"（预算 150ms
仍阻塞 600ms）。所以主路/改写自救都用 `_LazyPool`（`shutdown(wait=False,
cancel_futures=True)`）。

## 对外 API

- `search(question, limit=8)`   —— 只 SearXNG（保持 v1 行为，供旧脚本/基准复现）
- `search_all(question, limit=8)` —— 全部腿融合（推荐；`net sub=search` 走这个）
- `probe()` —— 环境体检

## 诚实边界

1. 本机没有可用的通用大引擎（Bing 降级、其余封禁），通用网页召回天花板很低，靠垂直源补；
2. API 侧有配额：GitHub 搜索未认证 10 次/分钟、Crossref 需要限速、StackExchange 未认证必失败；
3. 中文问题不走英文 API（CJK 占比 ≥35% 直接跳过）；
4. `degraded` / `quality` / `rescue` 如实反映上游状态，任何一路失败都写进 `errors`，绝不假装成功。
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

from . import apis, cache, degrade, engines_cn, engines_open, searx, spec
from .apis import english_query, route_engines
from .hit import (PRIOR, Hit, cjk_ratio, informative, is_homepage, is_repo_root,
                  plan_queries, prior_of)
from .rank import API_LABELS, CURATED_ENGINES, fuse, rank_v2
from .searx import DEFAULT_ENDPOINT, TECH_CATEGORIES, fetch
#: 关掉 API 直连（基准对比/离线时用）
APIS_DISABLED = os.getenv("DAH_SEARCH_APIS", "1") == "0"

#: 中文占比达到这个值就算"中文查询"：第二条腿不再问 `it` 类英文技术引擎。
#:
#: 定 0.30 的依据（2026-11-24，起因「搜高考试卷很弱」）：本机 SearXNG 的 `it` 类别启用的是
#: mdn / microsoft learn / github / hackernews / arxiv，**全是英文技术源**。拿
#: 「北京高考英语真题下载」(cjk=1.00)、「高考数学试卷 pdf」(cjk=0.67)、
#: 「2024 新课标 I 卷 数学 试题 答案」(cjk=0.67) 去问它们，返回 SQL Server Management
#: Studio / autocomplete 属性 / MCreator 模组 / crossref DOI 论文，把真正命中的
#: sogou + gaokao.cn 结果挤出前列。0.30 让"中文里夹一句英文技术名词"
#: （如「怎么在 docker compose 里加 healthcheck」cjk=0.17）仍走 it 类别，不受影响。
CN_DOMINANT_CJK = 0.30

#: 中文查询的第二条腿要问的引擎（逗号分隔，传给 SearXNG `engines=`）。
#: 本机 SearXNG 可用引擎实测为：360search / arxiv / bing / github / hackernews /
#: mdn / microsoft learn / mwmbl —— 其中只有 bing 与 360search 对中文内容有真实索引。
CN_SEARCH_ENGINES = "bing,360search"

#: 主路总预算（毫秒）。到点只收已完成的腿，其余记进 `errors` 并如实少给结果。
#:
#: 定 9s 的依据（2026-11-23 实测，详见 `data/probe_leg_breakdown.py`）：
#: - 24 条样本里"最慢那条腿"是 p50 1.3s / p95 3.6s / max 4.6s（单独测 it 腿）；
#: - 但整次检索的最慢腿每次都不一样：general 4.3s、IETF 5.9s、apis 3.6s、mwmbl 2.0s；
#: - 8 查询验收的正常总耗时是 2~4s，偶发尾巴到 16s（上游抖动 + 多腿互相拖慢）。
#: 9s ≈ 正常值的 2~4 倍，正常查询不会被截断，而把偶发尾巴硬性截住。
SEARCH_DEADLINE_MS = int(os.getenv("DAH_SEARCH_DEADLINE_MS", "9000"))


class _Safe:
    """把一个可能抛异常的任务包成 (result, error)。"""

    @staticmethod
    def call(fn: Any, *args: Any, **kwargs: Any) -> tuple[Any, str]:
        try:
            return fn(*args, **kwargs), ""
        except Exception as exc:  # noqa: BLE001 - 单路失败必须降级而不是炸掉整体
            return None, f"{type(exc).__name__}: {exc}"


class _LazyPool:
    """`ThreadPoolExecutor` 的包装：离开 `with` 时**不等待**未完成的腿。

    为什么不能用标准 `with ThreadPoolExecutor(...)`：它退出时 `shutdown(wait=True)`，
    会把「到预算就返回」重新变回「等最慢那条腿」——deadline 就白设了（实测：
    预算 150ms + 一条 600ms 的慢腿，仍然阻塞 600ms 才返回）。

    这里改成 `shutdown(wait=False, cancel_futures=True)`：排队中的腿直接取消，
    已在跑的腿让它跑完（结果丢弃）。代价是慢腿的线程会活到它自己的超时，
    但那是**有上界**的（searx 15s / mwmbl 12s / apis 各自超时），不会无限挂住。
    """

    def __init__(self, max_workers: int) -> None:
        self._pool = ThreadPoolExecutor(max_workers=max_workers)

    def submit(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return self._pool.submit(fn, *args, **kwargs)

    def __enter__(self) -> "_LazyPool":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self._pool.shutdown(wait=False, cancel_futures=True)
        return False


def _dedupe_hits(hits: list[Hit]) -> list[Hit]:
    """同一 URL 只留一条，并把各腿的引擎标签并到那一条上（`web_pool` 要数"页"不数"条"）。"""
    seen: dict[str, Hit] = {}
    for hit in hits:
        existing = seen.get(hit.key)
        if existing is None:
            seen[hit.key] = hit
        else:
            existing.engines |= hit.engines
    return list(seen.values())


def _locator_of(question: str, quality: dict[str, Any]) -> str:
    """从门禁结论里取出「定位词」——整池唯一能确定主题的那个 token。

    `rare-token-miss:<token>` / `head-rare-miss:<token>` 的 reason 里直接带着它，
    不用重算；其它判死理由（`junk:*` / `off-topic` / `empty`）退回
    `degrade.distinctive_tokens()[0]`。太短的 ASCII 词（`js`/`io`）不当定位词：
    它们单独去查只会把整池替换成同名噪音。
    """
    reason = str((quality or {}).get("reason") or "")
    head, _, tail = reason.partition(":")
    token = ""
    if head in ("rare-token-miss", "head-rare-miss") and tail.strip():
        token = tail.strip()
    else:
        distinct = degrade.distinctive_tokens(question)
        token = distinct[0] if distinct else ""
    if not token:
        return ""
    if token.isascii() and len(token) < 3:
        return ""
    return token


def _locator_hits(token: str, *, timeout: float = 8.0) -> list[Hit]:
    """用单个「定位词」重查**按名字索引**的源（mwmbl + 官方 API），返回合并候选。

    为什么必须单独一条腿：`rare-token-miss` 说明整池里根本没有那个唯一能定位主题的词。
    此时继续拿整句话问同一批源毫无意义——Bing 已降级，API 的模糊匹配也只会命中
    `format`/`spec` 这类通用词。而 PyPI / npm / crates / GitHub 仓库 / mwmbl 都是
    **按名字索引**的：实测整句 `zstandard frame format spec` 问 ghrepos 回来的是
    `zazaly/SCAF`（无关的漫画格式项目），只问 `zstandard` 才回来 `facebook/zstd`。

    两条腿并发；都失败且一条没拿到时抛错，让外层把失败如实写进 `errors`。
    """
    out: list[Hit] = []
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = (
            pool.submit(_Safe.call, engines_open.fetch_mwmbl, token, limit=8, timeout=timeout),
            pool.submit(_Safe.call, apis.search_apis, token, timeout=timeout, max_engines=3),
        )
        for job in jobs:
            got, err = job.result()
            if err:
                failures.append(err)
                continue
            if not got:
                continue
            if isinstance(got, dict):
                out.extend(got.get("hits") or [])
                failures.extend(got.get("errors") or [])
            else:
                out.extend(got)
    if not out and failures:
        raise RuntimeError("; ".join(failures[:3]))
    return out


def search(question: str, *, limit: int = 8,
           endpoint: str = DEFAULT_ENDPOINT) -> dict[str, Any]:
    """只走 SearXNG 的检索（保留 v1 行为；不发 API 请求）。"""
    errors: list[str] = []
    primary: list[Hit] = []
    secondary: list[Hit] = []
    primary, err = _Safe.call(fetch, question, categories="", limit=10, endpoint=endpoint)
    if err:
        errors.append(f"primary: {err}")
    secondary, err = _Safe.call(fetch, question, categories=TECH_CATEGORIES, limit=20,
                                endpoint=endpoint)
    if err:
        errors.append(f"secondary: {err}")
    primary = primary or []
    secondary = secondary or []
    ranked = rank_v2(primary, secondary, question)[:limit]
    degraded = ""
    if not primary and not secondary:
        degraded = "bing-throttled" if not errors else "upstream-error"
    return {
        "question": question,
        "pool_size": len(primary) + len(secondary),
        "engines": sorted({e for hit in primary + secondary for e in hit.engines}),
        "degraded": degraded,
        "errors": errors,
        "results": [hit.as_dict() for hit in ranked],
    }


def search_all(question: str, *, limit: int = 8, endpoint: str = DEFAULT_ENDPOINT,
               engines: list[str] | None = None, web: bool = True,
               use_apis: bool | None = None, timeout: float = apis.DEFAULT_TIMEOUT,
               max_api_engines: int = 3, deadline_ms: int | None = None) -> dict[str, Any]:
    """多腿并发融合检索（推荐入口）。

    `deadline_ms` 是**主路总预算**（默认 `SEARCH_DEADLINE_MS`，环境变量
    `DAH_SEARCH_DEADLINE_MS` 可改）：到点只收已完成的腿，未完成的腿写进 `errors`。
    为什么需要它：总延迟 ≈ 最慢那条腿，而"最慢的是谁"每次都不一样
    （2026-11-23 实测同一批查询：general 4.3s / IETF 5.9s / apis 3.6s / mwmbl 2.0s），
    所以**逐腿调超时只是把问题挪个位置**，只有总预算能给调用方一个确定的等待上限。
    """
    started = time.perf_counter()
    budget_ms = SEARCH_DEADLINE_MS if deadline_ms is None else max(0, int(deadline_ms))
    want_apis = (not APIS_DISABLED) if use_apis is None else bool(use_apis)
    errors: list[str] = []
    primary: list[Hit] = []
    secondary: list[Hit] = []
    authority: list[Hit] = []
    authority_query = ""
    trusted: list[Hit] = []
    api_payload: dict[str, Any] = {"hits": [], "engines": [], "reason": "", "errors": [], "quota": {}}

    with _LazyPool(max_workers=10) as pool:
        jobs: dict[str, Any] = {}
        if web:
            # 中文占主导时，第二条腿不能再用 `it` 类别。
            #
            # 实测（2026-11-24，起因「搜高考试卷很弱」）：`it` 类别在本机 SearXNG 里启用的是
            # mdn / microsoft learn / github / hackernews / arxiv —— 全是英文技术源。
            # 拿「北京高考英语真题下载」去问它们，返回的是 SQL Server Management Studio、
            # autocomplete 属性、MCreator 模组之类的垃圾，把真正命中的 sogou/gaokao 结果
            # 挤出 top3。中文查询问英文技术引擎，等于自己造噪声。
            #
            # 所以中文占主导时改问**中文引擎**（bing + 360search），类别置空（这两家都在
            # general 里）；mwmbl 那条腿单独跑、不看类别，仍有召回。
            cjk_heavy = cjk_ratio(question) >= CN_DOMINANT_CJK
            if cjk_heavy:
                secondary_engines = CN_SEARCH_ENGINES
                secondary_categories = ""
            else:
                secondary_engines = ""
                secondary_categories = TECH_CATEGORIES
            jobs["primary"] = pool.submit(_Safe.call, fetch, question,
                                          categories="", limit=10, endpoint=endpoint)
            # 第二条腿保持「一次问整个 it 分类」：实测拆成逐引擎并发反而更慢
            # （SearXNG 内部串行，三个请求会在它那里排队）——数据见 `searx.TECH_CATEGORIES`。
            jobs["secondary"] = pool.submit(_Safe.call, fetch, question,
                                            categories=secondary_categories, limit=20,
                                            endpoint=endpoint,
                                            engines=secondary_engines)
            # 第三条腿：确定性规范解析。问题里出现 RFC/PEP/CVE/CWE 编号时，规范地址是**算出来的**
            # （编号→固定 URL），直接构造再 HTTP 校验，不走搜索引擎。
            # 为什么不用 `site:` 限定官方站：2026-11-22 实测本机 SearXNG **完全忽略**该操作符
            # （带 site: 与不带返回同一批结果，site:developer.android.com 直接 0 条），
            # 那条路只会白付一次请求的延迟。
            jobs["authority"] = pool.submit(_Safe.call, spec.resolve, question)
            # 第三条腿（b）：IETF 标题检索。问题里出现项目名（`zstandard` / `webassembly`）时，
            # 规范本体是**按标题检索**能确定性拿到的，不必靠搜索引擎——
            # 实测 Bing 对 `zstandard frame format spec` 一条规范都召不回，而 datatracker
            # 一次请求就给出 RFC 8478 + RFC 9659。只对英文查询生效（函数内部自己判）。
            jobs["ietf"] = pool.submit(_Safe.call, spec.search_rfcs, question,
                                       limit=2, timeout=2.5)
            # 第四/五条腿：直连的独立引擎（不经 SearXNG、不经 Bing）。
            # mwmbl 实测中位 1.4s，恒开；sogou 移动版只对中文查询开（英文查询它没用）。
            jobs["mwmbl"] = pool.submit(_Safe.call, engines_open.fetch_mwmbl, question,
                                        limit=12, timeout=12.0)
            if cjk_ratio(question) >= 0.15:
                jobs["sogou"] = pool.submit(_Safe.call, engines_cn.fetch_sogou_mobile, question,
                                            limit=10, timeout=12.0)
        if want_apis:
            jobs["apis"] = pool.submit(_Safe.call, apis.search_apis, question,
                                       engines=engines, timeout=timeout,
                                       max_engines=max_api_engines)
        # ---- 收主路结果：等所有腿，但**不超过总预算** -------------------
        # 用 `wait(timeout=…)` 而不是逐条 `.result()`：后者会按顺序等到每一条，
        # 总延迟就等于最慢那条腿（实测同批查询里 4.3s / 5.9s / 3.6s / 2.0s 轮流当瓶颈）。
        # 到点后只收已完成的，未完成的腿如实记进 `errors`——**不假装它们返回了空**。
        remaining = budget_ms / 1000.0 - (time.perf_counter() - started)
        done, not_done = wait(list(jobs.values()), timeout=max(0.0, remaining))
        finished = {id(future): future for future in done}

        def _result_of(key: str) -> tuple[Any, str]:
            """取某条腿的结果；没在预算内完成 → (None, 'deadline …')。"""
            future = jobs.get(key)
            if future is None:
                return None, ""
            if id(future) not in finished:
                return None, f"deadline：主路 {budget_ms}ms 预算内未返回（该腿结果已放弃）"
            return future.result()

        searx_heal: dict[str, Any] = {}
        if "primary" in jobs:
            got, err = _result_of("primary")
            primary = got or []
            if err:
                errors.append(f"searx.general: {err}")
        if "secondary" in jobs:
            got, err = _result_of("secondary")
            secondary = got or []
            if err:
                errors.append(f"searx.tech: {err}")
        # SearXNG 是外部进程，掉了不会自己回来（实测：绑在启动它的进程树上，
        # shell 一退就没；重启也不自启）。判定「连不上」就后台拉起一次（去抖），
        # 本次搜索继续用直连引擎 —— 不阻塞，否则一次搜索会被拖到 40s+。
        _down = [err for err in errors
                 if err.startswith(("searx.general", "searx.tech")) and searx.looks_down(err)]
        if _down:
            # 自愈**绝不能**比它要修的问题更危险：它自己炸掉也不能拖垮整次搜索。
            try:
                searx_heal = searx.ensure_running()
            except Exception as exc:  # noqa: BLE001 - 自愈失败只记录，不影响本次结果
                searx_heal = {"started": False,
                              "reason": f"autostart-error: {type(exc).__name__}: {exc}"}
        if "authority" in jobs:
            got, err = _result_of("authority")
            authority = got or []
            if err:
                errors.append(f"spec.resolve: {err}")
            if authority:
                authority_query = "spec-resolver: " + " ".join(h.url for h in authority[:3])
        for leg in ("mwmbl", "sogou"):
            if leg not in jobs:
                continue
            got, err = _result_of(leg)
            if err:
                errors.append(f"{leg}: {err}")
            elif got:
                trusted.extend(got)
        ietf: list[Hit] = []
        if "ietf" in jobs:
            got, err = _result_of("ietf")
            ietf = got or []
            if err:
                errors.append(f"ietf-title-search: {err}")
        # 规范目录（WHATWG / W3C TR / TC39 / WebAssembly）：纯查表、零网络，
        # 所以不走线程池，直接在本线程补进 authority —— 它有"规范本体"的权威语义，
        # 与编号解析同档（位置先验 0.9）。见 `spec.resolve_known`。
        catalog = spec.resolve_known(question)
        if catalog:
            known = {hit.key for hit in authority}
            authority = list(authority) + [hit for hit in catalog if hit.key not in known]
        # IETF 命中并进 trusted（位置先验 0.75）而不是 authority（0.9）：
        # 它是**标题子串匹配**，只能证明「这条规范的标题里有这个词」，不能证明它回答了问题；
        # 给 0.9 会让一条同名的无关 RFC 压掉真正的答案（例：查 `python asyncio` 时
        # 一条标题含 python 的 RFC 不该赢过 docs.python.org）。排 trusted 最前是因为
        # 规范本体一旦命中，通常就是那一组里最该看的。
        trusted = ietf + trusted
        if "apis" in jobs:
            got, err = _result_of("apis")
            if err:
                errors.append(f"apis: {err}")
            elif got:
                api_payload = got
                errors.extend(f"api.{item}" for item in (got.get("errors") or []))

    overdue = len(jobs) - len(finished)

    api_hits: list[Hit] = list(api_payload.get("hits") or [])
    secondary = _dedupe_hits(secondary)
    ranked = fuse(primary, secondary, api_hits, question, limit=limit,
                  authority_hits=authority, trusted_hits=trusted)
    web_pool = len(primary) + len(secondary) + len(authority) + len(trusted)

    # ---- 质量门禁 + 两级自救 --------------------------------------------
    # 为什么需要这一层：本机 Bing 已降级（对技术查询返回词典页/教育门户/娱乐站，
    # 详见 `searx.py` 模块头），它仍是 `general` 分类里召回量最大的一路，
    # 所以「整池跑题」是常态而非偶发。判定跑题后**不再问 Bing**，只问策展/名字索引源。
    #
    # 自救分两级，按**代价**排序，便宜的先把活干完就不跑贵的：
    #   ① 定位词重查（约 1~3s）：拿门禁点名的那一个词去问 mwmbl + 官方 API；
    #   ② 改写重查（约 11~14s，带 marginalia）：去掉首词/把罕见词提前再问策展引擎。
    # 实测 `zstandard frame format spec`：只靠 ① 就拿回了 RFC 8478 + PyPI 包页（1.7s），
    # 再等 marginalia 那 11s 纯属浪费；而 `phase vocoder phasiness` 这种「词本身没问题、
    # 是上游跑题」的形态才需要 ②。
    quality = degrade.assess(question, ranked)
    rescue: dict[str, Any] = {"tried": [], "picked": "", "improved": False}
    locator = _locator_of(question, quality)
    reason = str(quality.get("reason") or "")
    # 自救也要吃同一个总预算，否则最坏情况下总延迟 = 主路 9s + 自救 14s ≈ 23s。
    # 两条自救各留出能跑完的余量：① 定位词重查 ~1~3s → 至少剩 1.5s 才开始；
    # ② 改写重查带 marginalia ~11~14s → 至少剩 4s 才开始（不够就如实报告"预算不足未自救"）。
    left_ms = budget_ms - (time.perf_counter() - started) * 1000
    locator_rescue = bool(web and locator) and left_ms >= 1500 and (
        quality["degenerate"] or reason.startswith("head-rare-miss"))
    web_rescue = bool(web) and quality["degenerate"] and left_ms >= 4000
    if (quality["degenerate"] or reason.startswith("head-rare-miss")) and web and not locator_rescue:
        rescue["skipped"] = f"budget（剩余 {int(left_ms)}ms 不足以做定位词重查）"

    stitched_locator: list[Hit] = []
    if locator_rescue:
        label = f"rescue:locator:{locator}"
        # **必须把剩余预算当超时传下去**：定位词重查内部还要并发问 mwmbl + 官方 API，
        # 它们各有自己的默认超时（8~12s）；如果只判"剩 1.5s 就开工"却不限它的时长，
        # 最坏情况就是 主路 9s + 定位词 8s ≈ 17s（2026-11-23 实测真发生过一次 12.6s）。
        locator_budget = max(1.0, left_ms / 1000.0)
        got, err = _Safe.call(_locator_hits, locator, timeout=min(timeout, locator_budget))
        rescue["tried"].append(label)
        if err:
            errors.append(f"{label}: {err}")
        elif got:
            stitched_locator = list(got)
            keys = {hit.key for hit in stitched_locator}
            primary = stitched_locator + [hit for hit in primary if hit.key not in keys]
            ranked = fuse(primary, secondary, api_hits, question, limit=limit,
                          authority_hits=authority, trusted_hits=trusted)
            quality = degrade.assess(question, ranked)
            rescue["improved"] = quality["verdict"] != "degenerate"

    # 第 1 阶段可能已经花掉一部分预算，所以这里**重新算余量**再决定跑不跑贵的第 2 阶段。
    left_ms = budget_ms - (time.perf_counter() - started) * 1000
    if web_rescue and quality["degenerate"] and left_ms < 4000:
        rescue["skipped"] = f"budget（剩余 {int(left_ms)}ms 不足以做改写重查）"
        web_rescue = False
    if web_rescue and quality["degenerate"]:
        variants = [v for v in degrade.rewrite_variants(question, max_variants=2)
                    if v and v != question]
        if variants:
            candidates: dict[str, list[Hit]] = {"main": ranked}
            # 同样用不 join 的池 + 预算内收集：改写腿最多花 `left_ms`，
            # 到点没回来的腿如实记 errors，而不是把调用拖到 14s。
            # 单腿超时也压到剩余预算（`wait` 到点只是不等了，线程仍会跑到自己的超时）。
            leg_timeout = max(1.0, left_ms / 1000.0)
            with _LazyPool(max_workers=len(variants) + 1) as pool2:
                pending: list[tuple[str, Any]] = [
                    (f"rescue:{v}",
                     pool2.submit(_Safe.call, engines_open.fetch_mwmbl, v, limit=12,
                                  timeout=min(12.0, leg_timeout)))
                    for v in variants
                ]
                # marginalia 精度最高（实测 10 条全相关、零页脚噪声）但慢（中位 ~11s），
                # 所以只在「已判定跑题」时用原查询打一次，并且给足超时——
                # 这个场景下用户要的是「别再给我垃圾」，慢一点换正确是值得的。
                pending.append(
                    ("rescue:marginalia",
                     pool2.submit(_Safe.call, engines_open.fetch_marginalia, question,
                                  limit=10, timeout=min(14.0, leg_timeout)))
                )
                done2, not_done2 = wait([future for _key, future in pending],
                                        timeout=max(0.0, left_ms / 1000.0))
                finished2 = {id(future) for future in done2}
                for key, future in pending:
                    rescue["tried"].append(key)
                    if id(future) not in finished2:
                        errors.append(f"{key}: deadline：总预算 {budget_ms}ms 内未返回")
                        continue
                    got, err = future.result()
                    if err:
                        errors.append(f"{key}: {err}")
                    elif got:
                        candidates[key] = got
            best_key, best_hits, best_report = degrade.pick_best(question, candidates)
            rescue["picked"] = best_key
            if best_hits and best_key != "main" and best_report["verdict"] != "degenerate":
                # 定位词命中排最前（每条都带那个唯一能定位主题的词，精度最高），
                # 改写自救命中紧随其后，最后才是已经不可信的 Bing 名次。
                head: list[Hit] = []
                seen_head: set[str] = set()
                for hit in list(stitched_locator) + list(best_hits):
                    if hit.key in seen_head:
                        continue
                    seen_head.add(hit.key)
                    head.append(hit)
                primary = head + [hit for hit in primary if hit.key not in seen_head]
                ranked = fuse(primary, secondary, api_hits, question, limit=limit,
                              authority_hits=authority, trusted_hits=trusted)
                quality = degrade.assess(question, ranked)
                rescue["improved"] = quality["verdict"] != "degenerate"

    # 四种降级标签 + 一个独立的限流标志（两个维度，避免把状态压进一个字符串）
    if not ranked:
        degraded = "no-results"
    elif quality["degenerate"]:
        degraded = quality["reason"]  # 如实报门禁理由，如 rare-token-miss:zstandard
    elif api_hits and not web_pool:
        degraded = "api-only"
    elif web_pool and not api_hits:
        degraded = "web-only"
    else:
        degraded = ""
    throttled = bool(web) and not web_pool and not any(err.startswith("searx") for err in errors)

    return {
        "question": question,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "pool": {"web": web_pool, "api": len(api_hits)},
        "engines": sorted({e for hit in primary + secondary + authority + trusted + api_hits
                           for e in hit.engines}),
        "authority_query": authority_query,
        "api_engines": list(api_payload.get("engines") or []),
        "api_query": api_payload.get("query") or "",
        "route": api_payload.get("reason") or "",
        "quota": api_payload.get("quota") or {},
        "quality": quality,
        "rescue": rescue,
        "degraded": degraded,
        "throttled": throttled,
        # 预算与实际被放弃的腿数：调用方据此判断"这是不是一次被截断的检索"。
        # 不写的话，模型只看到结果变少，不知道是被总预算截掉的。
        "deadline_ms": budget_ms,
        "overdue": overdue,
        "errors": errors,
        # 非空表示 SearXNG 没在跑、已尝试后台拉起（去抖）；上层应如实告诉模型
        # 「本次只含直连引擎，召回面偏窄」，不要让它把弱结果当全量。
        "searx_autostart": searx_heal,
        "results": [hit.as_dict() for hit in ranked],
    }


def probe(endpoint: str = DEFAULT_ENDPOINT) -> dict[str, Any]:
    """环境体检：SearXNG 可达性 + API 源清单 + 缓存状态。"""
    return {
        "searx": searx.probe(endpoint=endpoint),
        "api_engines": apis.describe(),
        "apis_disabled": APIS_DISABLED,
        "cache": cache.stats(),
        "notes": "本机代理不通时 Google/DDG/Brave 不可用；中文问题跳过英文 API",
    }


__all__ = [
    "API_LABELS", "CURATED_ENGINES", "DEFAULT_ENDPOINT", "PRIOR", "TECH_CATEGORIES", "Hit",
    "apis", "cache", "cjk_ratio", "degrade", "engines_cn", "engines_open", "english_query",
    "fetch", "fuse", "informative", "is_homepage", "is_repo_root", "plan_queries", "prior_of",
    "probe", "rank_v2", "route_engines", "search", "search_all", "searx",
]
