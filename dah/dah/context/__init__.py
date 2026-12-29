"""上下文层：结构化账本 + 事实抽取 + SQLite FTS5 检索 + 预算打包。

OWNED BY teammate: context。子模块：
- extract.py: 确定性关键事实抽取（路径/数字/决策/约束/参数/未决项）
- ledger.py : ContextFact 账本（JSONL 追加 + 内存索引，可复用）
- store.py  : SQLite FTS5（trigram 中文子串）检索
- packer.py : 预算内打包（分层优先级 + 去重 + citation 编号）+ 保真基准

对外接口（不得改签名，可加内部辅助函数）：
    extract.extract_facts(text, *, turn=0, source="user") -> list[ContextFact]
    ledger.Ledger(path).add(...)/list()/search()/close()/stats()
    store.ContextStore(db_path).add_facts()/search()/all_facts()/stats()/clear()
    packer.pack(store, queries, *, budget_chars=4000, must_keep_ids=None) -> PackResult
    packer.pack_facts(facts, *, budget_chars=4000, queries=None) -> PackResult
    packer.render(facts) -> str
    packer.fidelity_bench(*, turns=30, budget_chars=..., seed=7) -> dict  # 返回指标
"""

from __future__ import annotations

from .extract import extract_facts
from .ledger import Ledger
from .packer import fidelity_bench, pack, pack_facts, render
from .store import ContextStore

__all__ = [
    "extract_facts",
    "Ledger",
    "ContextStore",
    "pack",
    "pack_facts",
    "render",
    "fidelity_bench",
]
