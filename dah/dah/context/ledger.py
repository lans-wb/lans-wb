"""上下文事实账本（OWNED BY teammate: context）。

设计要点：
- 存储形态：JSONL，一行一个 ContextFact 的完整快照（追加写，天然可回放）；
- 崩溃安全：每次 add / close 立即 flush 落盘，进程崩了也不丢已确认的事实；
- 加载容错：坏行、非 dict、非法字段一律跳过，不因一行坏数据拖垮整个账本；
- 状态更新：close(fact_id) 追加一条 active=False 的快照（追加式，不重写文件）；
- 单线程使用（与 packer/store 同线程），不做锁。

接口：
    class Ledger:
        def __init__(self, path: str | Path)   # JSONL 文件，追加写
        def add(self, kind, text, *, key="", value="", turn=0, priority=2, source="user")
        def add_fact(self, fact: ContextFact) -> ContextFact
        def list(self, *, active_only=True, kinds=None, limit=None) -> list[ContextFact]
        def get(self, fact_id: str) -> ContextFact | None
        def close(self, fact_id: str) -> bool          # active=False
        def search(self, query: str, *, limit=8) -> list[ContextFact]
        def stats(self) -> dict
        def clear(self) -> None
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from ..schemas import ContextFact
from ..util import json_dumps, now_iso, short_id

#: 允许的 kind（与 schemas.FACT_KINDS 对齐，多留 evidence 便于外部写入证据类事实）
_ALLOWED_KINDS = frozenset(
    ("decision", "param", "constraint", "path", "number", "open", "fact", "evidence")
)


def _coerce_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: object, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("false", "0", "no", "n", ""):
            return False
        if lowered in ("true", "1", "yes", "y"):
            return True
    return default


class Ledger:
    """JSONL 追加式事实账本（内存索引 + 立即落盘）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._facts: dict[str, ContextFact] = {}
        self._order: list[str] = []
        self._load()

    # ------------------------------------------------------------------
    # 加载 / 落盘
    # ------------------------------------------------------------------
    def _load(self) -> None:
        """从 JSONL 加载账本；坏行跳过（容错是硬要求）。"""
        if not self.path.is_file():
            return
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except (ValueError, TypeError):
                continue
            fact = self._coerce_fact(data)
            if fact is None:
                continue
            self._upsert(fact)

    @staticmethod
    def _coerce_fact(data: object) -> ContextFact | None:
        """把一条 JSON 记录转成 ContextFact；非法记录返回 None。"""
        if not isinstance(data, dict):
            return None
        fact_id = str(data.get("fact_id") or "").strip()
        kind = str(data.get("kind") or "fact").strip()
        if not kind:
            return None
        if kind not in _ALLOWED_KINDS:
            # 未知 kind 也保留（宽松），但必须有内容
            kind = str(kind)[:32]
        text = data.get("text")
        value = data.get("value")
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        if not isinstance(value, str):
            value = "" if value is None else str(value)
        if not text and not value:
            return None
        if not fact_id:
            fact_id = short_id("fact", 8)
        return ContextFact(
            fact_id=fact_id,
            kind=kind,
            key=str(data.get("key") or ""),
            value=value,
            text=text,
            turn=_coerce_int(data.get("turn"), 0),
            priority=max(0, min(3, _coerce_int(data.get("priority"), 2))),
            source=str(data.get("source") or "user"),
            active=_coerce_bool(data.get("active"), True),
            ts=str(data.get("ts") or now_iso()),
        )

    def _upsert(self, fact: ContextFact) -> None:
        if fact.fact_id not in self._facts:
            self._order.append(fact.fact_id)
        self._facts[fact.fact_id] = fact

    def _append(self, fact: ContextFact) -> None:
        """追加一行并立即 flush：add 返回即已落盘。"""
        line = json_dumps(fact.to_dict()) + "\n"
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def _new_id(self) -> str:
        """生成账本内唯一的 fact_id（避开 schemas.short_id 同纳秒碰撞）。"""
        base = short_id("fact", 8)
        candidate = base
        suffix = 1
        while candidate in self._facts:
            candidate = f"{base}#{suffix}"
            suffix += 1
        return candidate

    def add(
        self,
        kind: str,
        text: str,
        *,
        key: str = "",
        value: str = "",
        turn: int = 0,
        priority: int = 2,
        source: str = "user",
    ) -> ContextFact:
        """新增一条事实并立即落盘。"""
        text = "" if text is None else str(text)
        if not value:
            value = text
        fact = ContextFact(
            fact_id=self._new_id(),
            kind=str(kind or "fact"),
            key=str(key or ""),
            value=str(value),
            text=text,
            turn=_coerce_int(turn, 0),
            priority=max(0, min(3, _coerce_int(priority, 2))),
            source=str(source or "user"),
        )
        return self.add_fact(fact)

    def add_fact(self, fact: ContextFact) -> ContextFact:
        """写入一个现成的 ContextFact（同 fact_id 视为更新，追加新快照）。"""
        if not isinstance(fact, ContextFact):
            raise TypeError(f"add_fact 需要 ContextFact，收到 {type(fact)!r}")
        if not fact.fact_id:
            fact.fact_id = self._new_id()
        existing = self._facts.get(fact.fact_id)
        if existing is not None:
            same_content = (
                existing.kind,
                existing.key,
                existing.value,
                existing.text,
            ) == (fact.kind, fact.key, fact.value, fact.text)
            if not same_content:
                # 外部构造的 id 碰撞：加后缀另存，绝不静默覆盖已有事实
                base = fact.fact_id
                suffix = 1
                while f"{base}#{suffix}" in self._facts:
                    suffix += 1
                fact.fact_id = f"{base}#{suffix}"
        self._append(fact)
        self._upsert(fact)
        return fact

    def close(self, fact_id: str) -> bool:
        """把一条事实标记为失效（active=False），追加快照落盘。"""
        fact = self._facts.get(str(fact_id))
        if fact is None:
            return False
        if not fact.active:
            return True
        fact.active = False
        self._append(fact)
        return True

    def clear(self) -> None:
        """清空账本（文件截断 + 内存清空）。"""
        self._facts.clear()
        self._order.clear()
        self.path.write_text("", encoding="utf-8")

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def list(
        self,
        *,
        active_only: bool = True,
        kinds: Iterable[str] | None = None,
        limit: int | None = None,
    ) -> list[ContextFact]:
        """按写入顺序列出事实，可按 active/kind 过滤与 limit 截断。"""
        kind_filter = set(kinds) if kinds else None
        result: list[ContextFact] = []
        for fact_id in self._order:
            fact = self._facts.get(fact_id)
            if fact is None:
                continue
            if active_only and not fact.active:
                continue
            if kind_filter is not None and fact.kind not in kind_filter:
                continue
            result.append(fact)
            if limit is not None and len(result) >= max(0, int(limit)):
                break
        return result

    def get(self, fact_id: str) -> ContextFact | None:
        return self._facts.get(str(fact_id))

    def search(self, query: str, *, limit: int = 8) -> list[ContextFact]:
        """子串/词匹配兜底检索（中文子串可直接命中），按相关度+新旧排序。"""
        query = (query or "").strip().lower()
        if not query:
            return []
        terms = [term for term in query.split() if term]
        scored: list[tuple[float, int, int, ContextFact]] = []
        for index, fact_id in enumerate(self._order):
            fact = self._facts.get(fact_id)
            if fact is None or not fact.active:
                continue
            key = fact.key.lower()
            value = fact.value.lower()
            text = fact.text.lower()
            score = 0.0
            if query in value:
                score += 4.0
            if query in key:
                score += 3.0
            if query in text:
                score += 2.0
            for term in terms:
                if term in text or term in value or term in key:
                    score += 1.0
            if score <= 0:
                continue
            scored.append((score, fact.turn, index, fact))
        # 相关度降序 → turn 新 → 写入晚，全确定性
        scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
        return [item[3] for item in scored[: max(0, int(limit))]]

    def stats(self) -> dict:
        """账本统计（确定性：kind 计数按名称排序）。"""
        kinds: dict[str, int] = {}
        active = 0
        for fact in self._facts.values():
            kinds[fact.kind] = kinds.get(fact.kind, 0) + 1
            if fact.active:
                active += 1
        return {
            "path": str(self.path),
            "count": len(self._facts),
            "active": active,
            "inactive": len(self._facts) - active,
            "kinds": {name: kinds[name] for name in sorted(kinds)},
        }

    def __len__(self) -> int:
        return len(self._facts)

    def __contains__(self, fact_id: object) -> bool:
        return str(fact_id) in self._facts


__all__ = ["Ledger"]
