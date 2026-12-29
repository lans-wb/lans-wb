"""DAH — Deterministic Agent Harness（非 LLM 确定性智能体内核）。

设计原则：
1. 全链路不调用任何大语言模型 / 外部 API；
2. 每一步都有结构化输入输出与可回溯证据；
3. 速度优先：纯 Python + SQLite，毫秒级阶段；
4. 上下文不丢：结构化账本 + FTS5 检索 + 预算内打包，而不是整段塞文本；
5. 大项目靠“契约 → 计划 → 门禁 → 归因修复”闭环，而不是一次性生成；
6. 深度靠确定性推理：证据图 + 规则前向链 + 溯因排序 + 最小诊断集 + 探针（不靠模型“想”）；
7. 能力靠协议复用：DAH 作 MCP client 调本地 sidecar（RAG/联网/计算机），
   作 MCP server 暴露给 DSH（工具前缀 mcp__dah__*）；
8. 思考可输出：think 把确定性推理/决策步骤逐条展开（不是 LLM 生发的文本），
   项目运行把每个决策写进 .dah/thoughts.jsonl；
9. 会反思：失败→修复成功后沉淀结构化经验，并转成下次项目的自动检查项。

注意（第 30 轮）：`STARTED_AT` 必须在**任何子模块之前**记录，并且要**主动**导入
`freshness`（不能懒加载）——常驻 MCP 进程靠它判断"磁盘上的代码是不是比进程里的新"，
基线晚记一毫秒就可能把漂移读成"一致"。详见 `dah/freshness.py` 的 docstring。
"""

from __future__ import annotations

import time as _time

#: 进程启动时刻（包导入即记，供 `dah.freshness` 做「磁盘 vs 进程」判定）
STARTED_AT: float = _time.time()

__version__ = "1.2.0"

from . import schemas  # noqa: F401  (便于 `from dah import schemas`)

# 必须在包导入期就 import：懒加载会让"基线"变成"第一次调用的时刻"，产生假阴性。
from . import freshness  # noqa: E402,F401

__all__ = ["__version__", "schemas", "STARTED_AT"]
