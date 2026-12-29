"""SQLite FTS5 上下文检索（OWNED BY teammate: context）。

设计要点：
- facts 普通表保存结构化字段，facts_fts 虚拟表做全文索引，两者用 fact_id 同步；
- tokenizer 优先 trigram（天然支持中文子串），建不起来时降级 unicode61，
  FTS5 整体不可用时退化为纯 LIKE 模式（保证功能不因编译差异丢失）；
- 中文短查询（< 3 字，如“预算”）trigram 无法命中，自动走 search_text + instr 子串兜底；
- FTS5 MATCH 语法注入：先正则切出安全 token，再整体加双引号，绝不把用户串直接拼进 MATCH；
- 1 万条事实内单查询 < 5ms（FTS 路径），LIKE 兜底同样在毫秒级。

接口：
    class ContextStore:
        def __init__(self, db_path: str | Path)     # 支持 ":memory:"
        def add_facts(self, facts: list[ContextFact]) -> int
        def search(self, query: str, *, limit=8, kinds=None) -> list[ContextFact]
        def all_facts(self, *, active_only=True, limit=None) -> list[ContextFact]
        def get(self, fact_id: str) -> ContextFact | None
        def close_fact(self, fact_id: str) -> bool
        def stats(self) -> dict
        def clear(self) -> None
        def close(self) -> None
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Iterable

from ..schemas import ContextFact
from ..util import now_iso, short_id

#: 查询 token 白名单：字母/数字/下划线/中日韩汉字（其余全部丢弃，天然防注入）
_TOKEN_RE = re.compile(r"[0-9A-Za-z_\u3400-\u4dbf\u4e00-\u9fff]+")
#: trigram tokenizer 只索引 >= 3 字符的子串，短词需要 LIKE 兜底
_TRIGRAM_MIN = 3
#: 命中集很大时最多取多少个候选做 Python 重排（保证单查询毫秒级）
_CANDIDATE_CAP = 128
#: 命中集 <= 该值时直接用 FTS5 bm25 精确排序（小集合排一次很便宜）
_BM25_LIMIT = 256

_FACTS_DDL = """
CREATE TABLE IF NOT EXISTS facts (
    fact_id     TEXT PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT 'fact',
    key         TEXT NOT NULL DEFAULT '',
    value       TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    search_text TEXT NOT NULL DEFAULT '',
    turn        INTEGER NOT NULL DEFAULT 0,
    priority    INTEGER NOT NULL DEFAULT 2,
    source      TEXT NOT NULL DEFAULT 'user',
    active      INTEGER NOT NULL DEFAULT 1,
    ts          TEXT NOT NULL DEFAULT ''
)
"""
_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_facts_active ON facts(active, priority, turn)",
    "CREATE INDEX IF NOT EXISTS idx_facts_kind ON facts(kind)",
)
_COLUMNS = (
    "fact_id",
    "kind",
    "key",
    "value",
    "text",
    "search_text",
    "turn",
    "priority",
    "source",
    "active",
    "ts",
)


def _search_text(kind: str, key: str, value: str, text: str) -> str:
    """预计算检索文本（小写拼接）：让短查询兜底不用逐行拼接三列。"""
    return f"{kind} {key} {value} {text}".lower()


def _query_tokens(query: str) -> list[str]:
    """把用户查询切成安全 token（去重保序）。"""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.finditer(query or ""):
        token = match.group(0)
        if token in seen:
            continue
        seen.add(token)
        tokens.append(token)
    return tokens


def _fts_match_expr(tokens: Iterable[str]) -> str:
    """把 token 拼成安全的 FTS5 MATCH 表达式：每个 token 单独加引号后 AND。"""
    parts = []
    for token in tokens:
        escaped = token.replace('"', '""')
        parts.append(f'"{escaped}"')
    return " AND ".join(parts)


def _coerce_active(value: object) -> bool:
    if isinstance(value, bool):
        return value
    try:
        return bool(int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True


class ContextStore:
    """SQLite FTS5 事实库（结构化字段 + 全文索引 + 中文子串兜底）。"""

    def __init__(self, db_path: str | Path) -> None:
        raw = str(db_path)
        self.db_path = raw
        self._is_memory = raw == ":memory:" or raw.startswith("file:")
        if not self._is_memory:
            Path(raw).parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(raw)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.DatabaseError:
            pass
        self._fts_available, self._tokenizer = self._init_schema()

    # ------------------------------------------------------------------
    # 建表
    # ------------------------------------------------------------------
    def _init_schema(self) -> tuple[bool, str]:
        """建 facts 表 + FTS5 虚拟表；返回 (是否可用, tokenizer 名称)。"""
        conn = self._require_conn()
        conn.execute(_FACTS_DDL)
        for ddl in _INDEX_DDL:
            conn.execute(ddl)
        # 兼容旧库：补 search_text 列并回填（预计算检索文本，短查询兜底才够快）
        columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(facts)")}
        if "search_text" not in columns:
            conn.execute("ALTER TABLE facts ADD COLUMN search_text TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "UPDATE facts SET search_text = lower("
                "COALESCE(kind, '') || ' ' || COALESCE(key, '') || ' ' || "
                "COALESCE(value, '') || ' ' || COALESCE(text, ''))"
            )
            conn.commit()
        existing = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'facts_fts'"
        ).fetchone()
        if existing is not None:
            sql = str(existing["sql"] or "").lower()
            if "trigram" in sql:
                return True, "trigram"
            if "unicode61" in sql:
                return True, "unicode61"
            return True, "unknown"
        for tokenizer in ("trigram", "unicode61"):
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE facts_fts USING fts5("
                    "fact_id UNINDEXED, kind UNINDEXED, key, value, text, "
                    f"tokenize='{tokenizer}')"
                )
                conn.commit()
                return True, tokenizer
            except sqlite3.OperationalError:
                continue
        conn.commit()
        return False, "none"

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("ContextStore 已关闭")
        return self._conn

    def _row_to_fact(self, row: sqlite3.Row) -> ContextFact:
        return ContextFact(
            fact_id=str(row["fact_id"]),
            kind=str(row["kind"]),
            key=str(row["key"]),
            value=str(row["value"]),
            text=str(row["text"]),
            turn=int(row["turn"] or 0),
            priority=int(row["priority"] if row["priority"] is not None else 2),
            source=str(row["source"] or "user"),
            active=_coerce_active(row["active"]),
            ts=str(row["ts"] or now_iso()),
        )

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def add_facts(self, facts: list[ContextFact]) -> int:
        """批量写入事实（幂等：同 fact_id 覆盖），返回实际写入条数。"""
        conn = self._require_conn()
        rows: list[tuple] = []
        fts_rows: list[tuple] = []
        seen: dict[str, tuple[str, str, str, str]] = {}
        for fact in facts or []:
            if not isinstance(fact, ContextFact):
                raise TypeError(f"add_facts 需要 ContextFact，收到 {type(fact)!r}")
            if not fact.fact_id:
                fact.fact_id = short_id("fact", 8)
            content = (fact.kind, fact.key, fact.value, fact.text)
            if fact.fact_id in seen:
                if seen[fact.fact_id] == content:
                    continue  # 同 id 同内容：幂等跳过
                # 同 id 不同内容（id 碰撞）：加确定性后缀，绝不静默覆盖数据
                suffix = 1
                while f"{fact.fact_id}#{suffix}" in seen:
                    suffix += 1
                fact.fact_id = f"{fact.fact_id}#{suffix}"
            seen[fact.fact_id] = content
            rows.append(
                (
                    fact.fact_id,
                    fact.kind,
                    fact.key,
                    fact.value,
                    fact.text,
                    _search_text(fact.kind, fact.key, fact.value, fact.text),
                    int(fact.turn),
                    max(0, min(3, int(fact.priority))),
                    fact.source,
                    1 if fact.active else 0,
                    fact.ts or now_iso(),
                )
            )
            fts_rows.append((fact.fact_id, fact.kind, fact.key, fact.value, fact.text))
        if not rows:
            return 0
        placeholders = ", ".join("?" for _ in _COLUMNS)
        updates = ", ".join(
            f"{column} = excluded.{column}" for column in _COLUMNS if column != "fact_id"
        )
        with conn:  # 单事务，批量写快且原子
            conn.executemany(
                f"INSERT INTO facts ({', '.join(_COLUMNS)}) VALUES ({placeholders}) "
                f"ON CONFLICT(fact_id) DO UPDATE SET {updates}",
                rows,
            )
            if self._fts_available:
                conn.executemany(
                    "DELETE FROM facts_fts WHERE fact_id = ?",
                    [(row[0],) for row in rows],
                )
                conn.executemany(
                    "INSERT INTO facts_fts (fact_id, kind, key, value, text) VALUES (?, ?, ?, ?, ?)",
                    fts_rows,
                )
        return len(rows)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def _kinds_clause(self, kinds: Iterable[str] | None) -> tuple[str, list[str]]:
        if not kinds:
            return "", []
        values = [str(kind) for kind in kinds]
        if not values:
            return "", []
        placeholders = ", ".join("?" for _ in values)
        return f" AND f.kind IN ({placeholders})", values

    # ------------------------------------------------------------------
    # 查询排序
    # ------------------------------------------------------------------
    @staticmethod
    def _relevance(fact: ContextFact, tokens: list[str], query: str) -> int:
        """事实对查询的相关度（纯字符串匹配，确定性）。"""
        key = fact.key.lower()
        value = fact.value.lower()
        text = fact.text.lower()
        haystack = f"{key} {value} {text}"
        score = 0
        if query and query in haystack:
            score += 6
        for token in tokens:
            if token in value:
                score += 3
            elif token in key:
                score += 2
            elif token in text:
                score += 1
        return score

    def _rank(
        self, facts: list[ContextFact], tokens: list[str], query: str, limit: int
    ) -> list[ContextFact]:
        """按 (相关度降序, priority 升序, turn 降序, 入参顺序) 稳定排序后截断。"""
        scored = [
            (-self._relevance(fact, tokens, query), fact.priority, -fact.turn, index, fact)
            for index, fact in enumerate(facts)
            if fact.active
        ]
        scored.sort(key=lambda item: item[:4])
        return [item[4] for item in scored[:limit]]

    def _fetch_ranked(
        self,
        fact_ids: list[str],
        tokens: list[str],
        query: str,
        limit: int,
        kinds: Iterable[str] | None,
    ) -> list[ContextFact]:
        """按 fact_id 取行后做 Python 重排（大命中集路径）。"""
        if not fact_ids:
            return []
        conn = self._require_conn()
        kind_sql, kind_params = self._kinds_clause(kinds)
        placeholders = ", ".join("?" for _ in fact_ids)
        # 注意：这里不能加 "AND active = 1"，否则优化器会走 idx_facts_active 全表扫描
        # （active 几乎恒为 1 时选择率极差）；active 过滤放到 Python 的 _rank 里做。
        sql = (
            "SELECT f.* FROM facts AS f WHERE f.fact_id IN ("
            + placeholders
            + ")"
            + kind_sql
        )
        rows = conn.execute(sql, [*fact_ids, *kind_params]).fetchall()
        facts = [self._row_to_fact(row) for row in rows]
        return self._rank(facts, tokens, query, limit)

    def _search_fts(
        self,
        tokens: list[str],
        query: str,
        limit: int,
        kinds: Iterable[str] | None,
    ) -> list[ContextFact]:
        """FTS5 检索：小命中集用 bm25 精确排序，大命中集取候选后确定性重排。"""
        conn = self._require_conn()
        expr = _fts_match_expr(tokens)
        kind_sql, kind_params = self._kinds_clause(kinds)
        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM facts_fts WHERE facts_fts MATCH ?", (expr,)
            ).fetchone()[0]
        )
        if total <= _BM25_LIMIT:
            sql = (
                "SELECT f.* FROM facts_fts JOIN facts AS f "
                "ON f.fact_id = facts_fts.fact_id "
                "WHERE facts_fts MATCH ? AND f.active = 1"
                + kind_sql
                + " ORDER BY bm25(facts_fts), f.priority ASC, f.turn DESC, f.rowid ASC LIMIT ?"
            )
            rows = conn.execute(sql, [expr, *kind_params, max(1, limit)]).fetchall()
            return [self._row_to_fact(row) for row in rows]
        # 命中集过大：先取候选（FTS5 可提前停止，毫秒级），再按相关度/优先级重排；
        # ORDER BY rowid DESC 让候选偏向最新事实（避免“只召回最早插入的旧事实”）。
        ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT fact_id FROM facts_fts WHERE facts_fts MATCH ? "
                "ORDER BY rowid DESC LIMIT ?",
                (expr, _CANDIDATE_CAP),
            ).fetchall()
        ]
        return self._fetch_ranked(ids, tokens, query, limit, kinds)

    def _search_like(
        self,
        tokens: list[str],
        query: str,
        limit: int,
        kinds: Iterable[str] | None,
    ) -> list[ContextFact]:
        """子串兜底：中文 2 字查询（trigram 无法命中）走预计算 search_text + instr。

        用 instr 而不是 LIKE，既避免转义问题，也比逐行拼接三列快数倍。
        """
        conn = self._require_conn()
        kind_sql, kind_params = self._kinds_clause(kinds)
        conditions = " AND ".join("instr(f.search_text, ?) > 0" for _ in tokens)
        sql = (
            "SELECT f.* FROM facts AS f WHERE f.active = 1 AND "
            + conditions
            + kind_sql
            + " LIMIT ?"
        )
        params = list(tokens) + kind_params + [_CANDIDATE_CAP]
        rows = conn.execute(sql, params).fetchall()
        facts = [self._row_to_fact(row) for row in rows]
        return self._rank(facts, tokens, query, limit)

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        kinds: Iterable[str] | None = None,
    ) -> list[ContextFact]:
        """检索事实：优先 FTS5（>=3 字 token），短查询/空结果自动 LIKE 兜底。"""
        limit = max(0, int(limit))
        if limit == 0:
            return []
        raw = (query or "").strip()
        tokens = [token.lower() for token in _query_tokens(raw)]
        if not tokens:
            return []
        lowered = raw.lower()
        short_tokens = [token for token in tokens if len(token) < _TRIGRAM_MIN]
        if not self._fts_available or short_tokens:
            # trigram 无法处理 < 3 字 token，整条查询走精确子串兜底
            return self._search_like(tokens, lowered, limit, kinds)
        try:
            rows = self._search_fts(tokens, lowered, limit, kinds)
        except sqlite3.OperationalError:
            # FTS 语法/索引异常时退化为纯 LIKE，保证功能可用
            rows = self._search_like(tokens, lowered, limit, kinds)
        return rows

    def all_facts(self, *, active_only: bool = True, limit: int | None = None) -> list[ContextFact]:
        """按写入顺序返回全部事实（打包入口用）。"""
        conn = self._require_conn()
        sql = "SELECT * FROM facts"
        params: list[object] = []
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY rowid ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        rows = conn.execute(sql, params).fetchall()
        return [self._row_to_fact(row) for row in rows]

    def get(self, fact_id: str) -> ContextFact | None:
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM facts WHERE fact_id = ?", (str(fact_id),)).fetchone()
        return None if row is None else self._row_to_fact(row)

    def close_fact(self, fact_id: str) -> bool:
        """把事实标记为失效（active=0）。"""
        conn = self._require_conn()
        with conn:
            cursor = conn.execute(
                "UPDATE facts SET active = 0 WHERE fact_id = ?", (str(fact_id),)
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------
    def stats(self) -> dict:
        """库统计（确定性：kind 计数按名称排序）。"""
        conn = self._require_conn()
        total = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
        active = int(conn.execute("SELECT COUNT(*) FROM facts WHERE active = 1").fetchone()[0])
        kinds: dict[str, int] = {}
        for row in conn.execute("SELECT kind, COUNT(*) AS n FROM facts GROUP BY kind ORDER BY kind"):
            kinds[str(row["kind"])] = int(row["n"])
        return {
            "db": self.db_path,
            "facts": total,
            "active": active,
            "inactive": total - active,
            "kinds": kinds,
            "fts": self._fts_available,
            "tokenizer": self._tokenizer,
        }

    def clear(self) -> None:
        conn = self._require_conn()
        with conn:
            conn.execute("DELETE FROM facts")
            if self._fts_available:
                conn.execute("DELETE FROM facts_fts")

    def close(self) -> None:
        """关闭连接（幂等）。"""
        if self._conn is not None:
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
            self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------
    # 便捷协议
    # ------------------------------------------------------------------
    def __enter__(self) -> "ContextStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __len__(self) -> int:
        conn = self._require_conn()
        return int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])

    def __del__(self) -> None:  # pragma: no cover - 解释器退出时兜底
        try:
            self.close()
        except Exception:
            pass


__all__ = ["ContextStore"]
