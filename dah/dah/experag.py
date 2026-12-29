"""DAH 自己的「经验 RAG」：SQLite FTS5(trigram) 索引经验/教训/模式，供工具组检索复用。

OWNED BY teammate: knowledge（task-26 契约 `data/toolgroup_v2_contract.md` §3；task-31 补充中文召回）。

职责：
- 三类文档：`experience`（ExperienceStore 的 L1/L2 经验）、`lesson`（LessonStore 的教训）、
  `pattern`（`dah.experience.search_codebank` 的结果，可选，需显式 index）；
- FTS5 trigram 虚表 `experag_fts` + 普通表 `experag_meta`（供 prune/统计）；
- 按 `(kind, doc_id)` 幂等 upsert（先 DELETE 再 INSERT；meta 用 `INSERT OR REPLACE`）；
- 短 query（≤2 字符，如 2 字中文）trigram 匹配不到 → LIKE + Python 字符重叠打分兜底；
  MATCH 串按 token 双引号安全化，捕获 `sqlite3.OperationalError` 降级 LIKE；
- **零命中中文近似兜底（task-31）**：长度 ≥3 的 query 在前序路径 0 命中时，把 query 的
  CJK 连续片段切成 2-gram（`导入错误` → 导入/入错/错误），按 gram 命中数/总数打分
  （`score = 300 + 100*overlap_ratio`，source="gram"），解决「导入错误」查不到
  「导入失败」这类措辞差异；只在 0 命中触发，不影响既有 FTS/LIKE 排序；
- 确定性打分：FTS 路径 `score = 1000 - int(rank*100)`（rank 为 bm25 升级后的 0 基序号），
  标题命中 `+50`；同分按 `(kind, id)` 字典序；`score` 一律 int，无随机、无时间参与排序；
- `capture()`：构造合法 `Trajectory`（`gate_reports=[]`，`result` 用入参，不伪造门禁通过）
  → `record_trajectory` → `reflect` → `promote` → 写入 FTS；任一步失败 `ok=False`，
  `note` 说明已成功/失败步骤（不假装全成功）。

诚实边界：
- 只索引**结构化字段**（ExperienceEntry / Lesson / Trajectory / 调用方传入的 lesson dict），
  不把 DAH 模型自己生成的「知识」文本当知识索引；
- `rebuild()` 只重建 experience + lesson 两个数据源；pattern 数据源（codebank）不在默认
  重建路径，需要时由调用方把 `search_codebank` 结果通过 `index()` 显式写入；
- FTS5/trigram 不可用时自动降级普通表 + LIKE（`stats().fts=False`）；
- 2-gram 兜底只做「近似召回」：`导入错误` 能命中含 `导入` 的文档，但不会做同义词/语义理解，
  分数低（300~400 量级）且只在前序路径零命中时出现；`≤2 字 query` 行为保持不变；
- 库打不开/初始化失败时返回 `ok=False`（或 0/[]），不向调用方抛异常（工具组层会兜底）；
- 本模块不 `print` 到 stdout（MCP stdio 会被污染），调试信息只走 `sys.stderr`。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import paths, util

__all__ = [
    "ExperRag",
    "open_experag",
    "capture",
    "search",
    "upsert_many",
    "index_all",
    "stats",
    "prune",
    "DB_PATH",
    "MIN_QUERY_CHARS_FOR_FTS",
]

#: 默认库路径（测试通过 monkeypatch 覆盖，绝不写真实 data/）。
DB_PATH = paths.DATA_DIR / "experag.db"
#: 小于该字符数的 query 走 LIKE 兜底（trigram 需要 ≥3 字符才能匹配）。
MIN_QUERY_CHARS_FOR_FTS = 3

#: 支持的文档种类（task-33：新增 technique，供 decode 技巧沉淀；非法 kind 仍被拒绝）。
KINDS: tuple[str, ...] = ("experience", "lesson", "pattern", "technique")
#: 默认返回条数 / 上限。
DEFAULT_LIMIT = 6
MAX_LIMIT = 50
#: prune 默认保留条数 / 上限。
DEFAULT_KEEP = 800
MAX_KEEP = 10_000
#: 单字段入库上限（防止异常长文本把库/上下文撑爆）。
_FIELD_LIMIT = 4000
#: 标题入库上限。
_TITLE_LIMIT = 200

_FTS_SCHEMA = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS experag_fts USING fts5(
        kind,
        doc_id UNINDEXED,
        title,
        text,
        tags,
        tokenize='trigram'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS experag_meta (
        kind TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        ts TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (kind, doc_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_experag_meta_ts ON experag_meta(ts)",
)
#: FTS5 不可用时的普通表降级（同名，结构对齐，仅 LIKE 检索）。
_FALLBACK_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS experag_fts (
        kind TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (kind, doc_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS experag_meta (
        kind TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        ts TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (kind, doc_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_experag_meta_ts ON experag_meta(ts)",
)

_TOKEN_SPLIT_RE = re.compile(r"[\s,，。;；:：、/|()\[\]{}<>\"']+")
_LIKE_SPECIAL_RE = re.compile(r"([%_\\])")
#: CJK 连续片段（用于零命中时的 2-gram 兜底；bigram 由相邻两字组成）。
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
#: 2-gram 兜底基础分（低于 LIKE/gram 路径的既有 300 基，避免影响既有排序契约）。
GRAM_BASE_SCORE = 300


# ---------------------------------------------------------------------------
# 字段归一化 / 文档构造
# ---------------------------------------------------------------------------
def _clean(value: Any, limit: int = _FIELD_LIMIT) -> str:
    """空白归一 + 截断（确定性；None → ""）。"""

    text = util.normalize_space(str(value or ""))
    return util.clip(text, max(1, int(limit)))


def _one_line(value: Any, limit: int = _TITLE_LIMIT) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return util.clip(text, max(1, int(limit)))


def _tags_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _clean(value, 400)
    if isinstance(value, (list, tuple, set)):
        items = [_clean(item, 60) for item in value if str(item or "").strip()]
        return " ".join(dict.fromkeys(items))
    return _clean(value, 400)


def _sync_level() -> str:
    """经验库的 SQLite 同步级别（默认 OFF，可用 DAH_TELEMETRY_SYNC 覆盖）。

    为什么默认 OFF：这个库只存**可重建的学习/经验遥测**，不是用户数据。
    实测本机 fsync 极慢（单次约 170ms），WAL+NORMAL 下每次 open→写→close 要 500ms
    （close 触发的 WAL checkpoint 要 fsync），decode 这类高频调用会被拖到 0.8~2.3 秒；
    改成 OFF 后同样写入只需 8ms（实测 64 倍）。断电可能丢最近若干条经验，属可接受代价。
    想要传统持久性语义：设环境变量 DAH_TELEMETRY_SYNC=NORMAL（或 FULL）即可。
    """

    raw = (os.environ.get("DAH_TELEMETRY_SYNC") or "OFF").strip().upper()
    return raw if raw in {"OFF", "NORMAL", "FULL", "EXTRA"} else "OFF"


def _normalize_doc(raw: Any) -> dict[str, Any] | None:
    """把外部 doc dict 归一成 `{kind,doc_id,title,text,tags,ts}`；非法返回 None。"""

    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in KINDS:
        return None
    doc_id = str(raw.get("doc_id") or raw.get("id") or "").strip()
    if not doc_id:
        return None
    title = _one_line(raw.get("title"))
    text = _clean(raw.get("text"))
    tags = _tags_text(raw.get("tags"))
    if not (title or text or tags):
        return None
    ts = str(raw.get("ts") or "").strip()
    return {"kind": kind, "doc_id": doc_id, "title": title, "text": text, "tags": tags, "ts": ts}


def _experience_doc(entry: Any) -> dict[str, Any] | None:
    """ExperienceEntry → experience 文档（只拼结构化字段）。"""

    exp_id = str(getattr(entry, "exp_id", "") or "").strip()
    if not exp_id:
        return None
    level = str(getattr(entry, "level", "") or "")
    task_type = str(getattr(entry, "task_type", "") or "")
    env_tags = [str(item) for item in (getattr(entry, "env_tags", []) or [])]
    strategy = str(getattr(entry, "strategy", "") or "")
    conditions = str(getattr(entry, "conditions", "") or "")
    prevention = str(getattr(entry, "failure_prevention", "") or "")
    source_ids = [str(item) for item in (getattr(entry, "source_trajectory_ids", []) or [])]
    title = _one_line(f"[{level}] {strategy or task_type or '经验'}") or exp_id
    text = "\n".join(
        part
        for part in (
            f"level={level}",
            f"task_type={task_type}",
            f"strategy={strategy}",
            f"conditions={conditions}",
            f"failure_prevention={prevention}",
            f"source_trajectory_ids={','.join(source_ids)}",
            f"env_tags={','.join(env_tags)}",
        )
        if part.split("=", 1)[-1].strip()
    )
    return {
        "kind": "experience",
        "doc_id": exp_id,
        "title": title,
        "text": _clean(text),
        "tags": env_tags + ([level] if level else []),
        "ts": str(getattr(entry, "ts", "") or ""),
    }


def _lesson_doc(raw: Any, *, fallback_prefix: str = "lesson") -> dict[str, Any] | None:
    """Lesson / lesson dict → lesson 文档（只拼结构化字段）。"""

    if hasattr(raw, "to_dict"):
        try:
            payload = raw.to_dict()
        except Exception:  # noqa: BLE001 - 坏对象跳过
            return None
    elif isinstance(raw, dict):
        payload = dict(raw)
    else:
        return None
    error_class = str(payload.get("error_class") or "")
    task_type = str(payload.get("task_type") or "")
    signature = str(payload.get("signature") or "")
    root_cause = str(payload.get("root_cause") or "")
    fix = str(payload.get("fix") or "")
    fix_actions = payload.get("fix_actions") if isinstance(payload.get("fix_actions"), list) else []
    applicability = payload.get("applicability") if isinstance(payload.get("applicability"), dict) else {}
    probe = payload.get("probe") if isinstance(payload.get("probe"), dict) else {}
    doc_id = str(payload.get("id") or "").strip() or util.stable_hash(fallback_prefix, signature, root_cause, fix, length=12)
    title = _one_line(signature or root_cause or fix or f"{error_class} 教训") or doc_id
    text = "\n".join(
        part
        for part in (
            f"error_class={error_class}",
            f"task_type={task_type}",
            f"signature={signature}",
            f"root_cause={root_cause}",
            f"fix={fix}",
            f"fix_actions={json.dumps(fix_actions, ensure_ascii=False, default=str)}" if fix_actions else "",
            f"applicability={json.dumps(applicability, ensure_ascii=False, default=str)}" if applicability else "",
            f"probe={json.dumps(probe, ensure_ascii=False, default=str)}" if probe else "",
        )
        if part
    )
    if not text.strip():
        return None
    tags = [item for item in (task_type, error_class) if item]
    return {
        "kind": "lesson",
        "doc_id": doc_id,
        "title": title,
        "text": _clean(text),
        "tags": tags,
        "ts": str(payload.get("last_seen_ts") or payload.get("created_ts") or ""),
    }


def _trajectory_doc(trajectory: Any, *, fixes: Sequence[str], notes: Sequence[str], lessons: Sequence[dict]) -> dict[str, Any]:
    """capture 的轨迹文档（experience 类；只拼 trajectory + 调用方传入的结构化字段）。"""

    traj_id = str(getattr(trajectory, "traj_id", "") or "")
    task = str(getattr(trajectory, "goal", "") or "")
    task_type = str(getattr(trajectory, "task_type", "") or "")
    result = str(getattr(trajectory, "result", "") or "")
    project_key = str(getattr(trajectory, "project_key", "") or "")
    lines = [
        f"task={task}",
        f"task_type={task_type}",
        f"result={result}",
        f"project_key={project_key}",
    ]
    if fixes:
        lines.append("fixes=" + json.dumps(list(fixes), ensure_ascii=False, default=str))
    if notes:
        lines.append("notes=" + json.dumps(list(notes), ensure_ascii=False, default=str))
    if lessons:
        lines.append("lessons=" + json.dumps(list(lessons), ensure_ascii=False, default=str))
    return {
        "kind": "experience",
        "doc_id": f"traj:{traj_id}",
        "title": _one_line(task or f"{task_type} 任务经验"),
        "text": _clean("\n".join(lines)),
        "tags": [item for item in (task_type, f"result:{result}", "capture") if item],
        "ts": str(getattr(trajectory, "ts", "") or ""),
    }


def _query_tokens(query: str) -> list[str]:
    return list(dict.fromkeys(token for token in _TOKEN_SPLIT_RE.split(str(query or "")) if token))


def _escape_match(query: str) -> str:
    """把 query 拆 token 并双引号安全化（每个 token 包一层引号，内部引号翻倍）。"""

    tokens = _query_tokens(query)
    if not tokens:
        return ""
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _like_pattern(query: str) -> str:
    escaped = _LIKE_SPECIAL_RE.sub(r"\\\1", str(query or ""))
    return f"%{escaped}%"


def _cjk_bigrams(text: str) -> list[str]:
    """把文本中的连续 CJK 片段切成 2-gram（去重、保序）。

    例：`导入错误` → `["导入", "入错", "错误"]`。用于零命中时的近似中文召回
    （trigram 需连续 3 字，4 字短语无法只匹配其中 2 字）。
    """

    grams: list[str] = []
    for run in _CJK_RUN_RE.findall(str(text or "")):
        for index in range(len(run) - 1):
            grams.append(run[index : index + 2])
    return list(dict.fromkeys(grams))


# ---------------------------------------------------------------------------
# ExperRag
# ---------------------------------------------------------------------------
class ExperRag:
    """经验 RAG（SQLite FTS5 trigram + meta 表；失败降级为 `ok=False` 不抛）。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = db_path if db_path is not None else DB_PATH
        self._path = ":memory:" if str(raw) == ":memory:" else Path(raw)
        self._conn: sqlite3.Connection | None = None
        self._error = ""
        self._fts = True
        try:
            if self._path != ":memory:":
                self._path.parent.mkdir(parents=True, exist_ok=True)  # type: ignore[union-attr]
            self._conn = sqlite3.connect(str(self._path))
            self._conn.row_factory = sqlite3.Row
            self._conn.isolation_level = None
            # ⚠️ autocommit + 默认 journal_mode=delete 时，**每条 DML 都是一次独立事务**：
            # 建回滚日志 → 写 → fsync → 删日志。实测 decode 一次只写十几条语句却要 2.07 秒
            # （单条 execute 约 173ms），98% 的 decode 延迟都耗在这里，跟解码本身无关。
            # 仓库里 context/store.py、reflection.py、kit/storeops.py 早已是 WAL + NORMAL，
            # 这里补齐同一组 PRAGMA。:memory: 不支持 WAL，跳过。
            if self._path != ":memory:":
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute(f"PRAGMA synchronous={_sync_level()}")
                except sqlite3.Error:
                    pass  # PRAGMA 失败不影响功能，只影响速度
            self._init_schema()
        except Exception as exc:  # noqa: BLE001 - 库不可用降级，不抛给调用方
            self._error = f"{type(exc).__name__}: {exc}"
            self._conn = None

    # ---------------------------------------------------------------- 初始化
    def _init_schema(self) -> None:
        conn = self._conn
        assert conn is not None
        try:
            for statement in _FTS_SCHEMA:
                conn.execute(statement)
            self._fts = True
        except sqlite3.OperationalError:
            # 环境没有 FTS5/trigram：降级普通表，检索一律走 LIKE
            self._fts = False
            for statement in _FALLBACK_SCHEMA:
                conn.execute(statement)

    @property
    def path(self) -> str:
        return str(self._path)

    @property
    def error(self) -> str:
        """最近一次失败原因（成功路径为空串）。"""

        return self._error

    def close(self) -> None:
        """关闭连接（幂等）。"""

        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __enter__(self) -> "ExperRag":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------------------------------------------------------- 写入
    def index(self, docs: Iterable[dict[str, Any]]) -> int:
        """批量写入/覆盖文档；返回成功写入条数（库不可用返回 0，不抛）。"""

        conn = self._conn
        if conn is None:
            return 0
        count = 0
        try:
            for raw in docs or ():
                doc = _normalize_doc(raw)
                if doc is None:
                    continue
                ts = doc["ts"] or util.now_iso()
                conn.execute(
                    "DELETE FROM experag_fts WHERE kind = ? AND doc_id = ?",
                    (doc["kind"], doc["doc_id"]),
                )
                conn.execute(
                    "INSERT INTO experag_fts (kind, doc_id, title, text, tags) VALUES (?, ?, ?, ?, ?)",
                    (doc["kind"], doc["doc_id"], doc["title"], doc["text"], doc["tags"]),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO experag_meta (kind, doc_id, ts) VALUES (?, ?, ?)",
                    (doc["kind"], doc["doc_id"], ts),
                )
                count += 1
        except sqlite3.Error as exc:
            self._error = f"{type(exc).__name__}: {exc}"
        return count

    def upsert_many(self, docs: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """单事务批量 upsert（幂等；非法 doc 跳过并计入 `skipped`）。

        与 `index()` 的区别：整个批次在一个 SAVEPOINT 里完成（全成或全回滚），
        并返回结构化结果而不是条数；写库失败时 `ok=False`、`recorded=0`（已回滚），
        `skipped` 仍如实保留非法 doc 计数。返回键：
        `{"ok","recorded","skipped","db","note"}`，既有 API/返回键不变。
        """

        payload: dict[str, Any] = {
            "ok": False,
            "recorded": 0,
            "skipped": 0,
            "db": self.path,
            "note": "",
        }
        conn = self._conn
        if conn is None:
            payload["note"] = f"experag 不可用：{self._error}"
            return payload
        if isinstance(docs, dict):  # 宽容：单 doc 直接传也接受
            docs = [docs]
        valid: list[dict[str, Any]] = []
        skipped = 0
        try:
            for raw in docs or ():
                doc = _normalize_doc(raw)
                if doc is None:
                    skipped += 1
                    continue
                valid.append(doc)
        except Exception as exc:  # noqa: BLE001 - docs 迭代失败降级为 ok=False
            payload["skipped"] = skipped
            payload["note"] = f"读取 docs 失败：{type(exc).__name__}: {exc}"
            return payload

        savepoint = "experag_upsert_many"
        recorded = 0
        try:
            conn.execute(f"SAVEPOINT {savepoint}")
            for doc in valid:
                ts = doc["ts"] or util.now_iso()
                conn.execute(
                    "DELETE FROM experag_fts WHERE kind = ? AND doc_id = ?",
                    (doc["kind"], doc["doc_id"]),
                )
                conn.execute(
                    "INSERT INTO experag_fts (kind, doc_id, title, text, tags) VALUES (?, ?, ?, ?, ?)",
                    (doc["kind"], doc["doc_id"], doc["title"], doc["text"], doc["tags"]),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO experag_meta (kind, doc_id, ts) VALUES (?, ?, ?)",
                    (doc["kind"], doc["doc_id"], ts),
                )
                recorded += 1
            conn.execute(f"RELEASE {savepoint}")
        except sqlite3.Error as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            try:
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")
            except sqlite3.Error:  # pragma: no cover - 回滚失败只能如实报告
                pass
            payload["skipped"] = skipped
            payload["note"] = f"{self._error}（整批已回滚）"
            return payload
        return {
            "ok": True,
            "recorded": recorded,
            "skipped": skipped,
            "db": self.path,
            "note": "",
        }

    def _clear(self) -> int:
        conn = self._conn
        if conn is None:
            return 0
        try:
            removed = int(conn.execute("SELECT COUNT(*) FROM experag_meta").fetchone()[0])
            conn.execute("DELETE FROM experag_fts")
            conn.execute("DELETE FROM experag_meta")
            return removed
        except sqlite3.Error as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            return 0

    # ---------------------------------------------------------------- 重建
    def rebuild(self) -> dict[str, Any]:
        """从 ExperienceStore(active) + LessonStore(active) 重建索引。

        返回 `{"ok","docs","kinds","note"}`；任一时间源不可用时降级（note 说明），
        experag 本身不可用则 ok=False。
        """

        if self._conn is None:
            return {"ok": False, "docs": 0, "kinds": {}, "note": f"experag 不可用：{self._error}"}
        self._error = ""
        docs: list[dict[str, Any]] = []
        notes: list[str] = []
        docs.extend(self._collect_experience_docs(notes))
        docs.extend(self._collect_lesson_docs(notes))
        try:
            self._clear()
        except Exception as exc:  # noqa: BLE001 - 清空失败仍尝试写入
            notes.append(f"清空旧索引失败：{type(exc).__name__}: {exc}")
        indexed = self.index(docs)
        kinds: dict[str, int] = {}
        try:
            for row in self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM experag_meta GROUP BY kind ORDER BY kind"
            ):
                kinds[str(row["kind"])] = int(row["n"])
        except sqlite3.Error as exc:
            notes.append(f"统计失败：{type(exc).__name__}: {exc}")
        return {"ok": not self._error, "docs": indexed, "kinds": kinds, "note": "；".join(notes)}

    def _collect_experience_docs(self, notes: list[str]) -> list[dict[str, Any]]:
        try:
            from .experience import ExperienceStore

            store = ExperienceStore()
            try:
                entries = store._all_entries()
            finally:
                store.close()
        except Exception as exc:  # noqa: BLE001 - 数据源缺失降级为空
            notes.append(f"experience 源不可用：{type(exc).__name__}: {exc}")
            return []
        docs: list[dict[str, Any]] = []
        for entry in entries:
            if str(getattr(entry, "status", "") or "active") != "active":
                continue
            doc = _experience_doc(entry)
            if doc is not None:
                docs.append(doc)
        return docs

    def _collect_lesson_docs(self, notes: list[str]) -> list[dict[str, Any]]:
        try:
            from .reflection import LessonStore

            store = LessonStore()
            try:
                lessons = store.lessons(status="active", limit=500)
            finally:
                store.close()
        except Exception as exc:  # noqa: BLE001 - 数据源缺失降级为空
            notes.append(f"lesson 源不可用：{type(exc).__name__}: {exc}")
            return []
        docs: list[dict[str, Any]] = []
        for lesson in lessons:
            doc = _lesson_doc(lesson)
            if doc is not None:
                docs.append(doc)
        return docs

    # ---------------------------------------------------------------- 检索
    def search(self, query: str, *, kind: str = "", limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        """检索经验文档；返回 `[{"kind","id","title","text","score","source"}]`（确定性）。

        路径：<3 字符 → LIKE 兜底；≥3 字符 → FTS trigram（语法错误降级 LIKE）；
        以上任一路径 **0 命中** 且 query 含 CJK 时，再走 CJK 2-gram 重叠兜底
        （source="gram"），解决「导入错误」查不到「导入失败」这类近似措辞。
        """

        if self._conn is None:
            return []
        text = str(query or "").strip()
        if not text:
            return []
        safe_limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
        kind_filter = str(kind or "").strip().lower()
        try:
            if len(text) >= MIN_QUERY_CHARS_FOR_FTS:
                try:
                    hits = self._search_fts(text, kind_filter=kind_filter, limit=safe_limit)
                except sqlite3.OperationalError as exc:
                    self._error = f"FTS 查询失败，降级 LIKE：{type(exc).__name__}: {exc}"
                    hits = self._search_like(text, kind_filter=kind_filter, limit=safe_limit)
            else:
                # 既有契约：≤2 字 query 只走 LIKE 路径，不进入 gram 兜底
                hits = self._search_like(text, kind_filter=kind_filter, limit=safe_limit)
            if not hits and len(text) >= MIN_QUERY_CHARS_FOR_FTS:
                hits = self._search_gram(text, kind_filter=kind_filter, limit=safe_limit)
            return hits
        except sqlite3.Error as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            return []

    def _search_fts(self, query: str, *, kind_filter: str, limit: int) -> list[dict[str, Any]]:
        conn = self._conn
        assert conn is not None
        match = _escape_match(query)
        if not match:
            return self._search_like(query, kind_filter=kind_filter, limit=limit)
        sql = (
            "SELECT kind, doc_id, title, text, tags FROM experag_fts "
            "WHERE experag_fts MATCH ?"
        )
        params: list[Any] = [match]
        if kind_filter:
            sql += " AND kind = ?"
            params.append(kind_filter)
        sql += " ORDER BY bm25(experag_fts), kind ASC, doc_id ASC LIMIT ?"
        params.append(max(limit * 4, 20))
        rows = conn.execute(sql, tuple(params)).fetchall()
        query_lower = query.casefold()
        tokens = [token.casefold() for token in _query_tokens(query)]
        hits: list[dict[str, Any]] = []
        for rank, row in enumerate(rows):
            title = str(row["title"] or "")
            title_lower = title.casefold()
            title_hit = query_lower in title_lower or any(token in title_lower for token in tokens)
            score = 1000 - int(rank * 100)
            if title_hit:
                score += 50
            hits.append(
                {
                    "kind": str(row["kind"]),
                    "id": str(row["doc_id"]),
                    "title": title,
                    "text": str(row["text"] or ""),
                    "score": int(score),
                    "source": "fts",
                }
            )
        hits.sort(key=lambda item: (-item["score"], item["kind"], item["id"]))
        return hits[:limit]

    def _search_like(self, query: str, *, kind_filter: str, limit: int) -> list[dict[str, Any]]:
        """LIKE 兜底（短 query）：先 SQL LIKE 取候选，再 Python 子串/字符重叠打分。

        LIKE 用 ESCAPE 转义 `% _ \\`；若 LIKE 无候选（例如 2 字中文在文本中不连续出现），
        退化为全表扫描并按字符重叠打分，仍保持确定性排序。
        """

        conn = self._conn
        assert conn is not None
        pattern = _like_pattern(query)
        like_sql = (
            "SELECT kind, doc_id, title, text, tags FROM experag_fts "
            "WHERE (title LIKE ? ESCAPE '\\' OR text LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
        )
        like_params: list[Any] = [pattern, pattern, pattern]
        if kind_filter:
            like_sql += " AND kind = ?"
            like_params.append(kind_filter)
        like_sql += " ORDER BY kind ASC, doc_id ASC"
        try:
            rows = conn.execute(like_sql, tuple(like_params)).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if not rows:
            fallback_sql = "SELECT kind, doc_id, title, text, tags FROM experag_fts"
            fallback_params: list[Any] = []
            if kind_filter:
                fallback_sql += " WHERE kind = ?"
                fallback_params.append(kind_filter)
            fallback_sql += " ORDER BY kind ASC, doc_id ASC"
            rows = conn.execute(fallback_sql, tuple(fallback_params)).fetchall()
        query_lower = query.casefold()
        query_chars = {char for char in query if char.strip()}
        hits: list[dict[str, Any]] = []
        for row in rows:
            title = str(row["title"] or "")
            text = str(row["text"] or "")
            tags = str(row["tags"] or "")
            haystack = " ".join((title, text, tags)).casefold()
            contiguous = bool(query_lower) and query_lower in haystack
            overlap = sum(1 for char in query_chars if char in haystack)
            if not contiguous and overlap <= 0:
                continue
            score = 300
            if query_lower and query_lower in title.casefold():
                score += 50
            if query_lower and query_lower in text.casefold():
                score += 40
            if query_lower and query_lower in tags.casefold():
                score += 30
            score += min(overlap, 10) * 5
            hits.append(
                {
                    "kind": str(row["kind"]),
                    "id": str(row["doc_id"]),
                    "title": title,
                    "text": text,
                    "score": int(score),
                    "source": "like",
                }
            )
        hits.sort(key=lambda item: (-item["score"], item["kind"], item["id"]))
        return hits[:limit]

    def _search_gram(self, query: str, *, kind_filter: str, limit: int) -> list[dict[str, Any]]:
        """CJK 2-gram 重叠兜底（仅在前序路径 0 命中时调用）。

        - 触发条件：query 长度 ≥3 且含 CJK；`≤2 字 query` 仍只走既有 LIKE 路径；
        - 候选：按每个 gram 做 SQL LIKE（title/text/tags 三列，ESCAPE 转义），
          OR 合并候选集（gram 数少，323 条库实测查询开销可忽略）；
        - 打分：`score = int(GRAM_BASE_SCORE + 100 * 命中 gram 数 / gram 总数)`，
          source="gram"；同分按 (kind, id) 字典序，score 一律 int；
        - FTS/LIKE 已有命中时不会进入本路径，既有分数契约不变。
        """

        conn = self._conn
        assert conn is not None
        grams = _cjk_bigrams(query)
        if not grams:
            return []
        where_parts: list[str] = []
        params: list[Any] = []
        for gram in grams:
            pattern = _like_pattern(gram)
            where_parts.append(
                "(title LIKE ? ESCAPE '\\' OR text LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
            )
            params.extend((pattern, pattern, pattern))
        sql = (
            "SELECT kind, doc_id, title, text, tags FROM experag_fts WHERE ("
            + " OR ".join(where_parts)
            + ")"
        )
        if kind_filter:
            sql += " AND kind = ?"
            params.append(kind_filter)
        sql += " ORDER BY kind ASC, doc_id ASC"
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.OperationalError:
            # LIKE 不可用（极端降级）→ 全表取回，仍在 Python 里按同样规则打分
            fallback_sql = "SELECT kind, doc_id, title, text, tags FROM experag_fts"
            fallback_params: list[Any] = []
            if kind_filter:
                fallback_sql += " WHERE kind = ?"
                fallback_params.append(kind_filter)
            fallback_sql += " ORDER BY kind ASC, doc_id ASC"
            rows = conn.execute(fallback_sql, tuple(fallback_params)).fetchall()
        total = len(grams)
        hits: list[dict[str, Any]] = []
        for row in rows:
            title = str(row["title"] or "")
            text = str(row["text"] or "")
            tags = str(row["tags"] or "")
            haystack = " ".join((title, text, tags))
            matched = sum(1 for gram in grams if gram in haystack)
            if matched <= 0:
                continue
            ratio = matched / total
            score = int(GRAM_BASE_SCORE + 100 * ratio)
            hits.append(
                {
                    "kind": str(row["kind"]),
                    "id": str(row["doc_id"]),
                    "title": title,
                    "text": text,
                    "score": int(score),
                    "source": "gram",
                }
            )
        hits.sort(key=lambda item: (-item["score"], item["kind"], item["id"]))
        return hits[:limit]

    # ---------------------------------------------------------------- 统计 / 治理
    def stats(self) -> dict[str, Any]:
        """库统计：`{"ok","docs","kinds","db","size_bytes","fts"}`。"""

        if self._conn is None:
            return {
                "ok": False,
                "docs": 0,
                "kinds": {},
                "db": self.path,
                "size_bytes": 0,
                "fts": False,
                "note": f"experag 不可用：{self._error}",
            }
        try:
            kinds: dict[str, int] = {}
            docs = 0
            for row in self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM experag_meta GROUP BY kind ORDER BY kind"
            ):
                kinds[str(row["kind"])] = int(row["n"])
                docs += int(row["n"])
            size_bytes = 0
            if self._path != ":memory:":
                try:
                    size_bytes = int(Path(self._path).stat().st_size)
                except OSError:
                    size_bytes = 0
            return {
                "ok": True,
                "docs": docs,
                "kinds": kinds,
                "db": self.path,
                "size_bytes": size_bytes,
                "fts": bool(self._fts),
            }
        except sqlite3.Error as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            return {
                "ok": False,
                "docs": 0,
                "kinds": {},
                "db": self.path,
                "size_bytes": 0,
                "fts": False,
                "note": self._error,
            }

    def prune(self, *, keep: int = DEFAULT_KEEP, dry_run: bool = False) -> dict[str, Any]:
        """只保留最新 `keep` 条（按 ts DESC, kind, doc_id），其余从两表删除。

        `dry_run=True` 时**只统计不删除**，返回里带 `dry_run: True` 与将要删除的数量——
        给"预演"用。为什么加它：原先 prune 无任何确认即可删（第 39 轮实测：一次调用删掉
        153 条文档），违反项目自己的"删除类操作需 confirm"规矩。
        """

        conn = self._conn
        if conn is None:
            return {"ok": False, "before": 0, "after": 0, "removed": 0, "kept": 0, "note": f"experag 不可用：{self._error}"}
        try:
            keep_value = max(0, min(int(keep if keep is not None else DEFAULT_KEEP), MAX_KEEP))
        except (TypeError, ValueError):
            keep_value = DEFAULT_KEEP
        try:
            rows = conn.execute(
                "SELECT kind, doc_id, ts FROM experag_meta ORDER BY ts DESC, doc_id ASC, kind ASC"
            ).fetchall()
            before = len(rows)
            keep_keys = {(str(row["kind"]), str(row["doc_id"])) for row in rows[:keep_value]}
            removed = 0
            for row in rows[keep_value:]:
                key = (str(row["kind"]), str(row["doc_id"]))
                if key in keep_keys:  # pragma: no cover - 排序已保证不会出现
                    continue
                if not dry_run:
                    conn.execute("DELETE FROM experag_fts WHERE kind = ? AND doc_id = ?", key)
                    conn.execute("DELETE FROM experag_meta WHERE kind = ? AND doc_id = ?", key)
                removed += 1
            return {
                "ok": True,
                "before": before,
                # after = 调用**结束后**库里的真实条数（预演时没删，所以还是 before）
                "after": (before if dry_run else before - removed),
                "removed": removed,
                # kept = 裁剪**之后会剩下**多少（预演也按真实结果报，否则文案会出现
                # "keep=700 却说保留 800" 的自相矛盾）
                "kept": before - removed,
                "dry_run": bool(dry_run),
            }
        except sqlite3.Error as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "before": 0, "after": 0, "removed": 0, "kept": 0, "note": self._error}


# ---------------------------------------------------------------------------
# 模块级便捷接口（库不存在/为空时自动 rebuild；空库不报错）
# ---------------------------------------------------------------------------
def open_experag(db_path: str | Path | None = None) -> ExperRag:
    """打开经验 RAG（默认 `DB_PATH`；调用方负责 close 或用 with）。"""

    return ExperRag(db_path)


def search(query: str, *, kind: str = "", limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """检索经验；库不存在/为空时先自动 rebuild（空库 ok=True）。"""

    text = str(query or "").strip()
    db = str(DB_PATH)
    if not text:
        return {"ok": True, "hits": [], "total": 0, "db": db, "note": "empty-query"}
    rag = open_experag()
    try:
        if rag.error:
            return {"ok": False, "hits": [], "total": 0, "db": db, "note": rag.error}
        stats_payload = rag.stats()
        auto = ""
        if int(stats_payload.get("docs") or 0) == 0:
            rebuilt = rag.rebuild()
            auto = "auto-rebuilt" if rebuilt.get("ok") else f"auto-rebuild-failed: {rebuilt.get('note', '')}"
        hits = rag.search(text, kind=kind, limit=limit)
        return {"ok": True, "hits": hits, "total": len(hits), "db": db, "note": auto}
    finally:
        rag.close()


def index_all() -> dict[str, Any]:
    """从 ExperienceStore + LessonStore 全量重建索引；返回 rebuild 结果 + db。"""

    db = str(DB_PATH)
    rag = open_experag()
    try:
        result = rag.rebuild()
        result["db"] = db
        return result
    finally:
        rag.close()


def upsert_many(
    docs: Iterable[dict[str, Any]], *, db_path: str | Path | None = None
) -> dict[str, Any]:
    """模块级批量 upsert（默认全局 `DB_PATH`；可传 `db_path` 指向其它库）。

    返回 `{"ok","recorded","skipped","db","note"}`，与 `ExperRag.upsert_many` 一致；
    幂等（同 `(kind, doc_id)` 重复写不增行数），非法 doc 跳过并计入 `skipped`。
    """

    target = str(db_path) if db_path is not None else str(DB_PATH)
    rag = ExperRag(db_path if db_path is not None else DB_PATH)
    try:
        result = rag.upsert_many(docs)
        result["db"] = target
        return result
    finally:
        rag.close()


def stats() -> dict[str, Any]:
    """库统计（库不可用时 ok=False）。"""

    rag = open_experag()
    try:
        payload = rag.stats()
        payload["db"] = str(DB_PATH)
        return payload
    finally:
        rag.close()


def prune(*, keep: int = DEFAULT_KEEP, dry_run: bool = False) -> dict[str, Any]:
    """只保留最新 keep 条；`dry_run=True` 只统计不删。"""

    rag = open_experag()
    try:
        result = rag.prune(keep=keep, dry_run=dry_run)
        result["db"] = str(DB_PATH)
        return result
    finally:
        rag.close()


# ---------------------------------------------------------------------------
# capture：一次经验沉淀（轨迹 → L1/L2 → FTS）
# ---------------------------------------------------------------------------
def capture(
    *,
    task: str,
    task_type: str = "",
    result: str = "ok",
    project_key: str = "",
    workspace: str = "",
    lessons: Sequence[dict[str, Any]] = (),
    fixes: Sequence[str] = (),
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """一次经验沉淀：record_trajectory → reflect → promote → 入 FTS 索引。

    构造**合法 Trajectory**：`goal=task`、`task_type/result/project_key` 用入参、
    `gate_reports=[]`（不伪造门禁通过）、`phases` 记录 task/fix/note/lesson 结构化步骤。
    trajectory_id 由入参内容哈希得到（重复 capture 同一输入幂等）。
    任一步失败返回 `ok=False`，`note` 如实说明已完成/失败步骤。
    """

    from .schemas import Trajectory  # 局部 import，保持模块导入轻量

    task_text = _clean(task, 500)
    task_type_value = _clean(task_type or "capture", 60) or "capture"
    result_value = _clean(result or "ok", 40) or "ok"
    project_key_value = _clean(project_key or "", 120)
    workspace_value = _clean(workspace or "", 300)
    fixes_list = [_clean(item, 200) for item in (fixes or ()) if str(item or "").strip()]
    notes_list = [_clean(item, 200) for item in (notes or ()) if str(item or "").strip()]
    lesson_list = [dict(item) for item in (lessons or ()) if isinstance(item, dict)]

    traj_id = "traj_capture_" + util.stable_hash(
        task_text,
        task_type_value,
        result_value,
        project_key_value,
        workspace_value,
        *fixes_list,
        *notes_list,
        json.dumps(lesson_list, ensure_ascii=False, sort_keys=True, default=str),
        length=12,
    )
    phases: list[dict[str, Any]] = [
        {"phase": "task", "status": result_value, "detail": task_text[:200]},
    ]
    if fixes_list:
        phases.append({"phase": "fix", "status": "done", "fixes": fixes_list[:20]})
    if notes_list:
        phases.append({"phase": "note", "status": "done", "notes": notes_list[:20]})
    if lesson_list:
        phases.append({"phase": "lesson", "status": "recorded", "count": len(lesson_list), "lessons": lesson_list[:20]})
    trajectory = Trajectory(
        traj_id=traj_id,
        task_type=task_type_value,
        goal=task_text,
        project_key=project_key_value,
        phases=phases,
        result=result_value,
        gate_reports=[],
        duration_ms=0,
    )

    recorded = 0
    promoted = 0
    indexed = 0
    stage = "init"
    recorded_traj = False
    note = ""
    ok = False
    store = None
    rag = None
    try:
        from .experience import ExperienceStore

        stage = "open-experience-store"
        store = ExperienceStore()
        stage = "record-trajectory"
        store.record_trajectory(trajectory)
        recorded_traj = True
        stage = "reflect"
        created = store.reflect(trajectory)
        recorded = len(created)
        stage = "promote"
        promoted_entries = store.promote()
        promoted = len(promoted_entries)
        stage = "index"
        docs: list[dict[str, Any]] = []
        for entry in created:
            doc = _experience_doc(entry)
            if doc is not None:
                docs.append(doc)
        for entry in promoted_entries:
            doc = _experience_doc(entry)
            if doc is not None:
                docs.append(doc)
        docs.append(
            _trajectory_doc(trajectory, fixes=fixes_list, notes=notes_list, lessons=lesson_list)
        )
        for item in lesson_list:
            doc = _lesson_doc(item, fallback_prefix="capture")
            if doc is not None:
                docs.append(doc)
        rag = open_experag()
        indexed = rag.index(docs)
        ok = True
        note = (
            f"captured：recorded={recorded}（reflect 新增 L1）、promoted={promoted}（promote 新增 L2）、"
            f"indexed={indexed}（写入 FTS 文档）"
        )
    except Exception as exc:  # noqa: BLE001 - 失败降级，不向调用方抛
        ok = False
        note = (
            f"失败于 {stage}：{type(exc).__name__}: {exc}；"
            f"已完成 recorded_trajectory={recorded_traj}、recorded={recorded}、"
            f"promoted={promoted}、indexed={indexed}（未完成步骤不假装成功）"
        )
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响结果
                pass
        if rag is not None:
            try:
                rag.close()
            except Exception:  # noqa: BLE001
                pass
    return {
        "ok": ok,
        "trajectory_id": traj_id if recorded_traj else "",
        "recorded": recorded,
        "promoted": promoted,
        "indexed": indexed,
        "db": str(DB_PATH),
        "note": note,
    }
