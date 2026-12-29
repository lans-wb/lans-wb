"""DAH 大项目能力包（v0.2）：断点续传状态机 + AST 影响面 + 规模规划 + 合成压测 + 确定性重构。

四个硬问题（模块一一对应）：
1. 断点续传：``state.ProjectStateStore``（.dah/state.json 原子写；崩溃/门禁失败后 resume_plan；spec/plan/文件漂移检测；损坏自动 .bad 备份重建）；
2. 影响面：``impact.impact`` / ``impact.build_symbol_index``（改一个文件 → 波及文件/符号/测试/入口/循环依赖 + 建议任务；100+ 文件 <500ms）；
3. 规模化规划：``scale.module_graph`` / ``plan_milestones`` / ``estimate_project`` / ``validate_scale`` / ``split_tasks``；
4. 确定性重构：``refactor.rename_symbol`` / ``move_module``（跨文件 AST 改写定义+引用+import；dry_run 清单；歧义/冲突拒做；journal 落盘）。

压测：``stress.synthetic_spec`` / ``stress_plan`` / ``stress_large``（12 模块 40+ 任务 DAG，快速模式不跑 guard 门禁）。

只依赖标准库与既有 ``dah.*`` 模块；所有写盘走 ``dah.util`` 的原子写。
"""

from __future__ import annotations

from typing import Any

from .impact import build_symbol_index, impact
from .refactor import move_module, rename_symbol
from .scale import (
    estimate_project,
    module_graph,
    plan_milestones,
    split_tasks,
    validate_scale,
)
from .state import ProjectStateStore, load_plan_snapshot, plan_from_mapping

__version__ = "1.0.0"

#: 压测模块按需懒加载：避免 `python -m dah.bigproject.stress` 因包先导入本模块而重复执行。
_STRESS_EXPORTS: frozenset[str] = frozenset(
    {"synthetic_spec", "stress_plan", "stress_large", "blueprint_to_mapping", "SYNTH_KINDS"}
)


def __getattr__(name: str) -> Any:
    """懒加载 stress 公开符号（保持 ``from dah.bigproject import stress_plan`` 可用）。"""

    if name in _STRESS_EXPORTS:
        from . import stress as stress_module

        return getattr(stress_module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ProjectStateStore",
    "load_plan_snapshot",
    "plan_from_mapping",
    "build_symbol_index",
    "impact",
    "module_graph",
    "plan_milestones",
    "estimate_project",
    "validate_scale",
    "split_tasks",
    "rename_symbol",
    "move_module",
    "synthetic_spec",
    "stress_plan",
    "stress_large",
    "blueprint_to_mapping",
    "SYNTH_KINDS",
    "__version__",
]
