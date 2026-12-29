"""DAH Kit：能力注册表内核 + 11 个能力家族（v1.0 通用工具箱）。

架构一句话：**元数据在注册表，实现按家族分模块，schema/help/路由/报告全部由注册表生成。**

    用户/模型
      ↓  action + sub + params（2 个 MCP 工具，schema 恒定 token）
    toolgroup.dispatch  ──►  kit.REGISTRY.call(action)  ──►  <family>.run(sub, ...)
      │                            │                              │
      │                            ├─ Spec（名字/子命令/关键词/参数/示例/安全标签）
      │                            ├─ 未知 action/sub → 诚实失败 + 近似候选
      │                            └─ 异常兜底 → 可读失败（不炸协议层）
      └─ 预算裁剪 + 单块文本 + 明细落盘 + 交叉提示

家族（11 个，共 31 个 top-level action）：

- 数据面：file（文件系统）· text（文本处理）· data（结构化数据）· doc（Office/PDF）·
  media（图片/图表）· store（键值/队列/缓存）
- 环境面：net（HTTP/网页正文）· sys（系统信息/进程/剪贴板）· time（日期时间/cron）
- 产出面：report（模板渲染/报告组装）· flow（确定性多步编排，一次调用跑完一条流水线）

设计约束：核心**纯 stdlib**（零第三方依赖也能跑），PIL/PyYAML 等只做加速，缺了就降级；
所有写操作只能落在 CWD / DATA_DIR / params.workspace，删除进回收站；输出默认脱敏。
"""

from __future__ import annotations

from typing import Any, Sequence

from . import legacy, track
from .spec import SAFETY_TAGS, Spec, Sub, Registry, normalize_payload

#: 家族模块短名（顺序=加载顺序；缺失只记录不阻断，便于分批落地）
FAMILY_MODULES: tuple[str, ...] = (
    "fsops",
    "textops",
    "dataops",
    "netops",
    "sysinfo",
    "timeops",
    "mediaops",
    "docops",
    "storeops",
    "reportops",
    "flowops",
    "bankops",
)

#: help 分组布局（未列出的自动进「其他」，保证不漏项）
GROUP_LAYOUT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("文件/文本/数据", ("file", "text", "data")),
    ("网络/系统/时间", ("net", "sys", "time")),
    ("媒体/文档", ("media", "doc")),
    ("存储/报告/编排", ("store", "report", "flow", "bank")),
)

REGISTRY = Registry()
REGISTRY.load(FAMILY_MODULES)

#: 查询索引 = kit 家族 + legacy 子命令目录。help / 参数面 / 打错参数提示都查这一份，
#: 否则 legacy 家族（decode 的 44 个子命令）在 help 里等于不存在。
SPEC_INDEX: dict[str, Any] = legacy.spec_index(REGISTRY.specs)

#: legacy 子命令目录（`Spec` 的文档子集；help 明细与参数面提示共用）
LEGACY: dict[str, Any] = dict(legacy.LEGACY)

# ---- 由注册表生成的派生视图（toolgroup 直接 merge，不再手写第二份）----------
ACTIONS_EXT: tuple[str, ...] = REGISTRY.names()
HANDLERS_EXT: dict[str, Any] = dict(REGISTRY.handlers)
DOC_EXT: dict[str, dict[str, str]] = REGISTRY.docs()
KEYWORDS_EXT: dict[str, dict[str, int]] = REGISTRY.keywords()
GROUPS_EXT: tuple[tuple[str, tuple[str, ...]], ...] = REGISTRY.groups(GROUP_LAYOUT)


def call(action: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """执行一个家族 action（toolgroup 用这个入口，内部已做 sub 归一化与异常兜底）。"""
    return REGISTRY.call(action, task, params or {}, budget)


def set_dispatcher(fn: Any) -> None:
    """注入 toolgroup 的「执行不落盘」入口，供 flow 编排复用。"""
    REGISTRY.set_dispatcher(fn)


def dispatcher() -> Any:
    return REGISTRY.get_dispatcher()


def validate() -> list[str]:
    """注册表自检：返回错误清单（空=合规）。契约测试会断言为空。

    连 legacy 子命令目录一起校（`Sub.args` 是参数面契约，写错就等于给了错的参数名）。
    """
    problems = REGISTRY.validate()
    for name, spec in legacy.LEGACY.items():
        if name in REGISTRY.specs:
            problems.append(f"legacy.{name}: 与 kit 家族重名（会两条路各给一份声明）")
        seen: set[str] = set()
        for item in spec.subs:
            if item.name in seen:
                problems.append(f"legacy.{name}.{item.name}: 子命令重复声明")
            seen.add(item.name)
            problems.extend(f"legacy.{name}: {problem}" for problem in item.validate_args())
        if not spec.subs:
            problems.append(f"legacy.{name}: 子命令目录为空")
    return problems


def warnings() -> list[str]:
    """非致命提示（模块缺失等）。"""
    return REGISTRY.warnings()


def missing() -> list[str]:
    return list(REGISTRY.missing)


def stats() -> dict[str, Any]:
    return REGISTRY.stats()


def capability_lines(*, limit: int = 12, width: int = 52) -> list[str]:
    return REGISTRY.capability_lines(limit=limit, width=width)


def sub_params(action: str, sub: str) -> tuple[str, ...]:
    """某个家族 + 子命令声明的参数名（help 展示与「参数名打错」提示共用同一份声明）。"""
    if action in REGISTRY.specs:
        return REGISTRY.sub_params(action, sub)
    spec = legacy.LEGACY.get(action)
    item = spec.sub(str(sub or "").strip().lower()) if spec is not None else None
    return item.param_names if item is not None else ()


def sub_table(action: str, limit: int = 20) -> list[str]:
    """某个家族的 sub 明细（help/capability 用）。

    每行带**参数面声明**（`read（path,start?,lines?）`）——这是模型查「该传哪个参数名」
    的唯一入口；声明缺失的旧数据会退化成只显示子命令名，不会崩。
    超 limit 时明确写出还剩几个（静默截断会让模型以为只有这些）。
    """
    spec = SPEC_INDEX.get(action)
    if spec is None:
        return []
    total = len(spec.subs)
    shown = spec.subs[: max(0, int(limit))]
    rows = [f"{item.label()}：{item.when}" for item in shown]
    if total > len(shown):
        rows.append(f"…另有 {total - len(shown)} 个子命令未显示（dah_help query=<子命令名> 精确查）")
    return rows


def sub_rows(action: str, sub_names: Sequence[str], limit: int = 12) -> list[str]:
    """指定子集合的明细行（help 里按关键词命中时只显示命中的几个）。"""
    spec = SPEC_INDEX.get(action)
    if spec is None:
        return []
    wanted = [str(name) for name in sub_names]
    picked = [item for item in spec.subs if item.name in wanted]
    rows = [f"{item.label()}：{item.when}" for item in picked[: max(0, int(limit))]]
    if len(picked) > len(rows):
        rows.append(f"…另有 {len(picked) - len(rows)} 个匹配子命令未显示")
    return rows


__all__ = [
    "ACTIONS_EXT", "DOC_EXT", "FAMILY_MODULES", "GROUPS_EXT", "GROUP_LAYOUT", "HANDLERS_EXT",
    "KEYWORDS_EXT", "LEGACY", "REGISTRY", "SAFETY_TAGS", "SPEC_INDEX", "Spec", "Sub", "call",
    "capability_lines", "dispatcher", "legacy", "missing", "normalize_payload", "set_dispatcher",
    "stats", "sub_params", "sub_rows", "sub_table", "track",
    "validate", "warnings",
]
