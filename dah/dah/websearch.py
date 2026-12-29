"""`dah/websearch.py` —— 联网检索的**兼容入口**（实现已迁到 `dah/search/`）。

保留这个文件是为了不破坏已有调用方（`scripts/web_search_pro.py`、
`scripts/bench_web_search.py`、`tests/test_websearch.py` 都 `from dah import websearch`）。
新代码请直接用 `dah.search`。

## 现状（2026-11-21 实测，不是推测）

本机网页侧只剩 Bing 一家：代理 7890/7891 不通（Google/DDG/Brave 废）、360search 恒 0、
baidu/sogou/quark 要 CAPTCHA。Bing CN 会把长英文技术句重写成泛化结果
（`rust borrow checker lifetime error` → 「Rust 教程 / Rust on Steam」），
**这是召回失败，重排救不回来**。

于是检索层分三条腿，并发跑再融合：

| 腿 | 实现 | 作用 |
|---|---|---|
| SearXNG 主路 | `search/searx.py`（general，保 Bing 排序） | 广度 |
| SearXNG 辅路 | 同上（`categories=it,science,repos`） | 拉进 mdn/ms-learn/arxiv/github |
| 官方 API | `search/apis.py`（SE / GitHub Issues / MDN / npm / crates / MS Learn / arXiv） | **精度与召回**，绕开 Bing 重写 |

排序见 `search/rank.py`：`rank_v2` 保序重排（位置先验 0.48 + 域名先验 0.34 + 词覆盖 0.18，
仓库根 ×0.35）；`fuse` 把 API 精度信号与网页排序合成一个分数，并限制前 5 名里 API 占比 ≤70%。

## 实测

| 口径 | 基线（整句+默认分类） | rank_v2（仅 SearXNG） | 三路融合 |
|---|---|---|---|
| hit@3 | 58.3% | 75.0% | 见 `docs/BENCH.md` §11.8 |
| MRR | 0.583 | 0.694 | 同上 |

数字只代表**某一次测量窗口**（Bing 限流会同时压低基线和我方），不是 KPI。
排序逻辑的正确性用 `tests/test_websearch.py` 的合成夹具钉死。
"""

from __future__ import annotations

from .search import (  # noqa: F401 - 兼容导出
    API_LABELS,
    DEFAULT_ENDPOINT,
    PRIOR,
    TECH_CATEGORIES,
    Hit,
    apis,
    cache,
    cjk_ratio,
    fetch,
    fuse,
    informative,
    is_repo_root,
    plan_queries,
    prior_of,
    probe,
    rank_v2,
    search,
    search_all,
    searx,
)
from .search.hit import (  # noqa: F401 - 旧代码里可能引用的常量
    CODE_HOSTS,
    EN_STOP,
    NOISE_HOSTS,
    ZH_PREFIX_STOP,
    ZH_STOP,
)

__all__ = [
    "API_LABELS", "CODE_HOSTS", "DEFAULT_ENDPOINT", "EN_STOP", "Hit", "NOISE_HOSTS",
    "PRIOR", "TECH_CATEGORIES", "ZH_PREFIX_STOP", "ZH_STOP", "apis", "cache", "cjk_ratio",
    "fetch", "fuse", "informative", "is_repo_root", "plan_queries", "prior_of", "probe",
    "rank_v2", "search", "search_all", "searx",
]
