"""参数读取追踪：把「传了但没被读」变成一句显式提示（toolgroup 与 flow 共用）。

为什么需要：模型把参数名写错（`max_lines` 而不是 `lines`）时，handler 读不到它，于是
**静默按默认值执行**——结果看起来成功，但根本不是模型要的。这是和「静默截断」同一类的
隐蔽失败，必须自己说出来。

设计取舍（高精度优先，宁可漏报不可误报）：
- **只在能给出相近参数名时才提示**。纯无关参数（`zombie`）不提示：`netops`/`dataops` 各有一处
  把 params 复制出去（`dict(params)` / `{**params, …}`），复制品上的读取追踪不到，
  按「没被读」报警会给这两处制造误报。误报会教模型学错，所以只报**有明确候选**的。
- 任何整包遍历（`keys/items/values`/迭代/`{**params}`）之后记 `read_all`，此后不判定任何键——
  同样是为了不误报。
- 候选集 = **声明参数**（`Sub.args`）+ **实际被读到的参数名**。声明在前，因为
  `max_lines → lines` 这种笔误在 handler 根本没读 `lines` 时也得能对上。

这个模块被两个入口共用：
- `dah/toolgroup.py`：顶层 `dah` 调用（31 个 action）；
- `dah/kit/flowops.py`：`flow` 编排里的**每一步**（否则 flow 会把这类静默失败放大 12 倍）。
"""

from __future__ import annotations

import difflib
from typing import Any, Callable

#: 判定「传了但没被读」时忽略的管道字段（不是业务参数，报出来只是噪音）
PLUMBING: frozenset[str] = frozenset({"sub", "workspace", "_routed_from_task"})

#: 参数名相近判定阈值（difflib；0.55 能抓住 max_lines→lines、deep→depth、timeout_ms→timeout）
CLOSE_CUTOFF = 0.55

#: 提示里最多点名几个参数（多说无用，只留最可能是笔误的）
NOTICE_LIMIT = 2

#: 声明参数查询签名：(action, sub) -> 参数名元组
Declared = Callable[[str, str], tuple[str, ...]]


class TrackedParams(dict):
    """会记录「哪些键被真正读过」的 params。

    只观测、不改语义：所有读方法原样返回。
    """

    __slots__ = ("_given", "_read", "_read_all")

    def __init__(self, data: dict[str, Any]) -> None:
        super().__init__(data)
        self._given: tuple[str, ...] = tuple(str(key) for key in data)
        self._read: set[str] = set()
        self._read_all = False

    # ---- 观测 -------------------------------------------------------------
    def _mark(self, key: Any) -> None:
        if isinstance(key, str):
            self._read.add(key)

    def get(self, key: Any, default: Any = None) -> Any:  # noqa: D102 - dict 语义不变
        self._mark(key)
        return super().get(key, default)

    def __getitem__(self, key: Any) -> Any:  # noqa: D105
        self._mark(key)
        return super().__getitem__(key)

    def __contains__(self, key: Any) -> bool:  # noqa: D105
        self._mark(key)
        return super().__contains__(key)

    def setdefault(self, key: Any, default: Any = None) -> Any:  # noqa: D102
        self._mark(key)
        return super().setdefault(key, default)

    def pop(self, key: Any, *args: Any) -> Any:  # noqa: D102
        self._mark(key)
        return super().pop(key, *args)

    def keys(self) -> Any:  # noqa: D102 - 整包读，不能再判定任何键未使用
        self._read_all = True
        return super().keys()

    def values(self) -> Any:  # noqa: D102
        self._read_all = True
        return super().values()

    def items(self) -> Any:  # noqa: D102
        self._read_all = True
        return super().items()

    def __iter__(self) -> Any:  # noqa: D105
        self._read_all = True
        return super().__iter__()

    # ---- 供提示使用 -------------------------------------------------------
    def peek(self, key: Any, default: Any = None) -> Any:
        """读值但**不计入**已读（提示逻辑查 sub 用，不能因此改变判定）。"""
        return dict.get(self, key, default)

    @property
    def given(self) -> tuple[str, ...]:
        return self._given

    @property
    def read_keys(self) -> set[str]:
        return set(self._read)

    @property
    def read_all(self) -> bool:
        return self._read_all


def _default_declared(action: str, sub: str) -> tuple[str, ...]:
    """从注册表取子命令声明的参数名（延迟导入，避免 kit 装配期循环）。"""
    try:
        from . import REGISTRY

        return REGISTRY.sub_params(action, sub)
    except Exception:  # noqa: BLE001 - 取不到声明就退化成「只用已读参数」，不影响主流程
        return ()


def candidates(action: str, tracked: TrackedParams, declared: Declared | None = None) -> tuple[str, ...]:
    """参数名候选集：本 sub 的**声明参数** + 实际被读到的参数名（声明在前）。"""
    lookup = declared or _default_declared
    try:
        declared_names = lookup(action, str(tracked.peek("sub") or ""))
    except Exception:  # noqa: BLE001
        declared_names = ()
    merged: list[str] = []
    for name in (*declared_names, *sorted(tracked.read_keys)):
        if name and name not in merged:
            merged.append(name)
    return tuple(merged)


def unused(action: str, tracked: TrackedParams) -> tuple[list[tuple[str, str]], list[str]]:
    """拆成 ([(错名, 建议), …], [无关名, …])；整包遍历时两者都空。"""
    if not isinstance(tracked, TrackedParams) or tracked.read_all:
        return [], []
    pool = candidates(action, tracked)
    if not pool:
        return [], []
    read = tracked.read_keys
    hints: list[tuple[str, str]] = []
    others: list[str] = []
    for key in sorted(tracked.given):
        if key in read or key in PLUMBING or key.startswith("_"):
            continue
        close = [
            item
            for item in difflib.get_close_matches(key, list(pool), n=3, cutoff=CLOSE_CUTOFF)
            if item not in tracked.given
        ]
        if close:
            hints.append((key, close[0]))
        else:
            others.append(key)
    return hints, others


def notice(action: str, tracked: TrackedParams, declared: Declared | None = None, *, prefix: str = "") -> str:
    """生成一句提示；无可建议的笔误时返回空串（只报高置信度的那类）。"""
    hints, _others = unused(action, tracked)
    if not hints:
        return ""
    parts = [f"{key} 未被读取，可能想用 {fix}" for key, fix in hints[:NOTICE_LIMIT]]
    if len(hints) > NOTICE_LIMIT:
        parts.append(f"等 {len(hints) - NOTICE_LIMIT} 个别的参数名")
    return f"提示：{prefix}参数 " + "；".join(parts)
