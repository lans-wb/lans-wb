"""SearXNG 抓取层（本机 127.0.0.1:8888），带 TTL 缓存与空结果短缓存。

## 本机能用的引擎（2026-11-22 重测，见 docs/BENCH.md §12）

**关键变化：Bing 已不可信。** 同一 IP 实测（ensearch/mkt/setlang/format=rss/cookie 各种组合都试过）：

- `zstandard frame format spec` → 智慧树网、online-dice.com、百度贴吧汉化求助帖
- `webassembly tail call proposal` → 中国成人短剧站（aiduanju.blog / hongdouapp.com / reel-store.com）
- `phase vocoder phasiness` / `phase vocoder` / `phase` → **三个不同查询返回完全相同的词典页**

也就是说 Bing 的返回**语义上与本机脱钩**，但仍伪装成正常结果页（HTTP 200、10 条、结构完整）。
所以排序层必须自己判「是否跑题」（`degrade.assess`），不能信引擎名次。

代理 7890/7891 不通 → Google/DDG/Brave 全废；baidu/m.baidu/xueshu 全系列验证码；
桌面 sogou 返回 3811 字节封禁页；so.com / yandex 是 CAPTCHA。

**360search 是「中文专用引擎」**（2026-11-23 实测纠正）：旧结论「360search 恒 0」已过时——
它现在有返回，但**只对中文有效**：

- `Vue3 响应式原理 Proxy 依赖收集` → 前 6 条全是 CSDN/腾讯云的 Vue3 源码分析长文（比 Bing 那侧还准）
- `zstandard frame format spec` → 前 6 条是 `pandas.DataFrame.to_stata` / `to_json` / `to_csv`（完全无关）

所以它不是「坏引擎」而是「单一语种引擎」，按 `CN_ONLY_ENGINES` + 查询 CJK 占比做闸门：
非中文查询把 360 独家命中的条目丢掉（被 bing 等多家共同命中的保留，多家指向同一页是弱证据）。

**实测可用的召回面**（`<slm2-root>\\scripts\\searxng\\settings.yml` 里 keep_only 已配置）：

- `general` 分类 → bing（不可信，保留只为兜底召回）+ **mwmbl**（开源社区索引，JSON API）
  + 360search（仅中文，见上）
- `it` 分类 → mdn / microsoft learn / **hackernews**（HN Algolia）
- `categories=science` → arxiv

mwmbl 是 2026-11-22 新增的关键补强：`webassembly tail call proposal` 的首条
`v8.dev/blog/wasm-tail-call`、`rust borrow checker` 的 `rust-lang/rust#57170` 都来自它，
而这些 Bing 一条都没给。

## 两路都抓的理由

SearXNG 只查「请求 categories 里启用的引擎」：`general` 拿不到 mdn/mslearn/hackernews，
`it` 拿不到 mwmbl/bing。所以主路保综合召回，辅路拿技术引擎补充。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any

from . import cache
from .hit import Hit, cjk_ratio

#: 本机 SearXNG JSON 接口（可用 DAH_SEARCH_URL 覆盖）
DEFAULT_ENDPOINT = os.getenv("DAH_SEARCH_URL", "http://127.0.0.1:8888/search")

#: **只对中文查询可靠**的引擎。非中文查询里它们独家命中的条目一律丢掉：
#: 实测 `zstandard frame format spec` 走 360search 回来的是 `pandas.DataFrame.to_stata`
#: （与查询毫无关系），而且因为排在 SearXNG 返回的前几条，位置先验还会给它高分。
#: 语言判定与 `degrade.cjk_ratio` 同一个口径（≥0.15 视为中文查询）。
CN_ONLY_ENGINES = frozenset({"360search"})
#: 中文查询判定阈值（与 `search_all` 里 sogou 腿的开关保持同一个数）
CN_QUERY_RATIO = 0.15

#: 技术查询的补充召回分类。**只用 `it`**，不用 `it,science,repos`：
#: 实测同一查询 general 452ms / `it` 983ms / `it,science,repos` 1912ms，
#: 而多出来的 `science` 那只负责 arxiv（约 1.4s，且我们已有 arXiv 直连 API 覆盖），
#: `repos` 那一格本机 SearXNG 目前没有产出（github 引擎无结果）。
#: 要更广的召回用 `apis.py` 的官方 API，而不是继续加 SearXNG 分类。
#:
#: **不要拆成逐引擎并发请求**（2026-11-23 实测否掉）：`it` 里三家（mdn / microsoft learn /
#: hackernews）单独问各 1.0~3.6s，一次问整个分类 3.3~8.0s；看起来"拆开并发"能省时间，
#: 实测反而更慢——**SearXNG 内部串行处理，三个并发请求会在它那里排队**：
#:
#: | 查询 | 一次问分类 | 拆 3 个并发问 |
#: |---|---|---|
#: | `phase vocoder phasiness` | 3305ms | 5184ms |
#: | `rust borrow checker` | 4920ms | 8017ms |
#:
#: 所以这一腿保持"一次问分类"，靠主线程池与其它腿并发来压总延迟。
TECH_CATEGORIES = "it"

UA = "dah-websearch/1.0"


def _rows_to_hits(rows: list[dict[str, Any]]) -> list[Hit]:
    return [
        Hit(title=str(r.get("title") or ""), url=str(r.get("url") or ""),
            snippet=str(r.get("snippet") or ""), engines=set(r.get("engines") or []),
            quality=float(r.get("quality") or 0.5))
        for r in rows if str(r.get("url") or "").startswith("http")
    ]


def _hits_to_rows(hits: list[Hit]) -> list[dict[str, Any]]:
    return [{"title": h.title, "url": h.url, "snippet": h.snippet,
             "engines": sorted(h.engines), "quality": h.quality} for h in hits]


def fetch(query: str, *, categories: str = "", limit: int = 10, timeout: float = 15.0,
          endpoint: str = "", engines: str = "") -> list[Hit]:
    """抓一路 SearXNG 结果。失败抛异常（由调用方汇总成 degraded/errors，不吞掉）。

    `engines` 传逗号分隔的引擎名（如 `"mwmbl,hackernews"`）时只问这几家，
    用来做**定向自救**：判定整池跑题后，只拿策展索引重试改写过的查询，
    避免再去问已经降级的 Bing、把延迟和垃圾一起拉回来。
    """
    base = endpoint or DEFAULT_ENDPOINT
    key = cache.key_of("searx", base, query, categories, str(limit), engines)
    cached = cache.read(key)
    if cached is not None:
        return _rows_to_hits(cached)
    params: dict[str, Any] = {"q": query, "format": "json", "limit": limit}
    if categories:
        params["categories"] = categories
    if engines:
        params["engines"] = engines
    url = f"{base}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 本机固定地址
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    hits: list[Hit] = []
    for row in payload.get("results") or []:
        link = str(row.get("url") or "")
        if not link.startswith("http"):
            continue
        hits.append(Hit(
            title=str(row.get("title") or ""),
            url=link,
            snippet=str(row.get("content") or ""),
            engines={str(row.get("engine") or "?")},
        ))
    # 语种闸门：非中文查询丢掉「只有中文专用引擎命中」的条目（见模块头 360search 一节）。
    # 判据是「**独家**命中」（engines 是单引擎集合，所以等价于 `hits.engines <= CN_ONLY`）：
    # 同一页若也被 bing 命中，那是两家共识，不该丢。
    # 过滤放在写缓存之前：缓存键里带 query，语言不会变，存过滤后的结果是确定的。
    if cjk_ratio(query) < CN_QUERY_RATIO:
        hits = [hit for hit in hits
                if not (hit.engines and hit.engines <= CN_ONLY_ENGINES)]
    cache.write(key, _hits_to_rows(hits))
    return hits


def probe(*, endpoint: str = "", timeout: float = 6.0) -> dict[str, Any]:
    """SearXNG 是否活着（给上层做诚实降级说明；不抛异常）。

    **timeout 默认 6s，不是 1.5s**（2026-12-12 修）：SearXNG 冷启动后第一次查询要预热
    bing/mwmbl/360 等引擎，实测首查 2~8s。原来 1.5s 会把「刚起来、还热不起来」的实例
    误报成 `reachable: false`——2026-12-12 排障时它就这样把已经 `healthz: OK` 的实例
    报成不可达，害得判断方向错了。探针宁可慢一点，也不能说假话。
    """
    base = endpoint or DEFAULT_ENDPOINT
    try:
        hits = fetch("ping", limit=1, timeout=timeout, endpoint=base)
        return {"ok": True, "endpoint": base, "reachable": True, "sample": len(hits)}
    except Exception as exc:  # noqa: BLE001 - 探测不该炸
        return {"ok": False, "endpoint": base, "reachable": False,
                "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 自愈：SearXNG 是**外部进程**，不会自己常驻（实测：它绑在启动它的进程树上，
# 那个 shell 一退出它就没了；机器重启也不会自己回来）。所以「搜索突然变差」
# 的根因往往不是 DAH，而是这个依赖掉了。这里做**最小自愈**：
# 一旦搜索时判定它不可达，就后台拉起一次（去抖），本次搜索先用直连引擎继续。
# 只拉起、不等待——等它 ready 会把一次搜索拖到 40s 以上，那是更糟的体验。
# ---------------------------------------------------------------------------

#: 启动脚本（可选）。设置 `DAH_SEARX_START` 指向本机 SearXNG 启动脚本。
START_SCRIPT_CANDIDATES: tuple[str, ...] = (
    os.getenv("DAH_SEARX_START", ""),
)

#: 两次自愈尝试的最小间隔（秒）。SearXNG 冷启动要 20~40s，太频繁只会堆进程。
AUTOSTART_DEBOUNCE_S = 600.0

#: 这些字样说明是「连不上」（而不是「连上了但结果不好」）。
_DOWN_MARKERS = (
    "10061",              # WinError 10061 目标计算机积极拒绝
    "actively refused",
    "积极拒绝",
    "connection refused",
    "拒绝",
    "errno 111",          # POSIX ECONNREFUSED
)

_AUTOSTART: dict[str, Any] = {"last_attempt": 0.0, "pid": 0, "last_result": ""}


def looks_down(error_text: str) -> bool:
    """这段错误文本是不是「服务没在跑」而不是「跑着但结果差」。"""
    low = str(error_text or "").lower()
    return any(marker.lower() in low for marker in _DOWN_MARKERS)


def start_script() -> str:
    """找到可用的启动脚本路径；没有就返回空串。"""
    for candidate in START_SCRIPT_CANDIDATES:
        if candidate and os.path.isfile(candidate):
            return candidate
    return ""


def ensure_running(*, debounce_s: float = AUTOSTART_DEBOUNCE_S,
                   now: float | None = None) -> dict[str, Any]:
    """SearXNG 判定不可达时，**后台**拉起一次（去抖，不等待就绪）。

    返回结构可直接塞进 payload 让上层如实说明：
    - `{"started": True, "pid": ..}` 刚拉起，本次搜索仍只含直连引擎
    - `{"started": False, "reason": "debounced"}` 近期已试过，不重复堆进程
    - `{"started": False, "reason": "no-start-script"}` 本机没有启动脚本
    """
    ts = time.time() if now is None else float(now)
    since = ts - float(_AUTOSTART["last_attempt"] or 0.0)
    if _AUTOSTART["last_attempt"] and since < debounce_s:
        return {"started": False, "reason": "debounced",
                "since_s": round(since, 1), "pid": int(_AUTOSTART["pid"] or 0),
                "last_result": _AUTOSTART["last_result"]}

    script = start_script()
    _AUTOSTART["last_attempt"] = ts
    if not script:
        _AUTOSTART["last_result"] = "no-start-script"
        return {"started": False, "reason": "no-start-script",
                "hint": "设置环境变量 DAH_SEARX_START 指向 SearXNG 启动脚本"}

    flags = 0
    if os.name == "nt":  # Windows：脱离父进程树，父进程退出不带走它
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        proc = subprocess.Popen(  # noqa: S603 - 本机固定脚本，参数不含用户输入
            ["cmd.exe", "/c", script],
            cwd=os.path.dirname(script) or None,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True,
        )
    except Exception as exc:  # noqa: BLE001 - 拉起失败要如实返回，不炸搜索
        _AUTOSTART["last_result"] = f"spawn-failed: {exc}"
        return {"started": False, "reason": f"spawn-failed: {type(exc).__name__}: {exc}",
                "script": script}

    _AUTOSTART["pid"] = int(proc.pid)
    _AUTOSTART["last_result"] = "spawned"
    return {"started": True, "pid": int(proc.pid), "script": script,
            "note": "已在后台拉起 SearXNG，约 20~40s 后就绪；本次结果只含直连引擎"}
