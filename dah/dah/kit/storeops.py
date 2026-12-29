"""dah/kit/storeops.py — 存储家族：键值 / 队列 / 计数器 / 统计（SQLite，纯 stdlib）。

为什么智能体需要一个 store：多步任务要在调用之间记住中间结果（"上一轮算出来的
供应商名单"、"待处理的 URL 队列"），而 `context` 那套是"事实账本"（给人看的），
不是给程序用的 KV。这里就是程序侧的草稿纸：小、快、可 TTL、可队列。

边界：单值 ≤1MB；TTL 惰性过期；`clear` 需要 confirm；库文件固定在 DATA_DIR。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import paths
from . import result as R
from . import safety
from .spec import Spec, Sub

#: 单值上限（字符）
MAX_VALUE = 1 << 20

#: 默认命名空间
DEFAULT_NS = "default"

SPEC = Spec(
    name="store",
    subs=(
        Sub("get", "读取键值（TTL 过期视为不存在）", "key, ns?"),
        Sub("set", "写入键值（对象自动 JSON，可设 TTL）", "key, value, ns?, ttl?"),
        Sub("del", "删除键", "key, ns?"),
        Sub("list", "列出键（可按前缀过滤）", "ns?, prefix?, limit?"),
        Sub("queue", "队列：push/pop/peek/size", "op, payload?, ns?, limit?"),
        Sub("counter", "计数器：incr/read/set", "op, name?, ns?, delta?"),
        Sub("stats", "存储统计（命名空间/键数/库大小）", "ns?"),
        Sub("clear", "清空命名空间（需 confirm=true）", "ns, confirm?"),
    ),
    when="键值/队列/计数器/临时存储（跨调用记住中间结果）",
    args="sub?, key?, value?, ns?, ttl?, op?, prefix?, limit?",
    example='{"action":"store","params":{"sub":"set","key":"todo","value":{"a":1},"ttl":3600}}',
    keywords={
        "键值": 3, "存起来": 3, "缓存": 3, "计数器": 3, "队列": 3, "任务队列": 3,
        "临时存储": 3, "草稿": 3, "kv3": 1, "存一下": 3, "读写缓存": 2,
    },
    module=__name__,
    cost="fast",
    safety=("state:write",),
    notes="库文件 data/kit_store.db；单值 ≤1MB；TTL 到点即失效（过期键 get 失败、list 不列）；空队列 pop 是失败",
)


# ---------------------------------------------------------------------------
# 连接与建表（每次调用开、关，避免长连接持有）
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    ns TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated INTEGER NOT NULL,
    expires INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ns, key)
);
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ns TEXT NOT NULL,
    payload TEXT NOT NULL,
    created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_queue_ns ON queue (ns, id);
CREATE TABLE IF NOT EXISTS counter (
    ns TEXT NOT NULL,
    name TEXT NOT NULL,
    value INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ns, name)
);
"""


def _db_path() -> Path:
    """库路径（运行期读 paths.DATA_DIR，便于测试用 monkeypatch 隔离）。"""
    return Path(paths.DATA_DIR) / "kit_store.db"


#: 本线程复用的连接（线程局部，避免跨线程共享 sqlite handle）
_LOCAL = threading.local()


def _connect() -> sqlite3.Connection:
    """取**本线程复用**的连接（不存在才新建 + 建表）。

    性能注记（本机 E: 盘实测，三组对照）：
    - rollback journal（默认）：每次 commit ~290ms（同步写穿透）；
    - WAL + 每次新建/关闭连接：关闭时触发 checkpoint 落盘，每次 300~430ms；
    - **WAL + 线程内复用连接、只 commit**：1~5ms ← 采用这个。
    store 是程序侧草稿纸，同进程串行使用长连接没有一致性风险；`journal_mode` 是持久属性。
    """
    directory = Path(paths.DATA_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    db_path = str(_db_path())
    cached = getattr(_LOCAL, "conn", None)
    if cached is not None and getattr(_LOCAL, "path", "") == db_path:
        return cached
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.execute("PRAGMA busy_timeout=3000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    conn.commit()
    _LOCAL.conn = conn
    _LOCAL.path = db_path
    return conn


def _ns(params: dict[str, Any]) -> str:
    raw = str(params.get("ns") or params.get("namespace") or DEFAULT_NS).strip()
    return safety.safe_name(raw, fallback=DEFAULT_NS)[:40]


@contextmanager
def _session():
    """一次调用的事务边界：正常结束 commit、异常回滚；**不关闭连接**（见 `_connect` 实测说明）。"""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _now() -> int:
    return int(time.time())


#: 数字字面量（int / float / 科学计数）：用于把存量文本还原成 number
_NUMBER_RE = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")


def _like_prefix(prefix: str) -> str:
    """把用户给的"前缀"安全地变成 SQL LIKE 模式。

    第 38 轮修的 bug：原来直接 `prefix.replace("%","") + "%"`，
    而 SQL LIKE 里 **`_` 是"任意单字符"通配**、`%` 是"任意串"通配。于是
    `prefix="t_"` 会匹配 `ttl0`（t + 任意字符 + …），`prefix="100%"` 还会被静默改语义。
    正确做法：转义 `\\`、`%`、`_`，再拼 `%`，配合 SQL 里的 `ESCAPE '\\'`。
    """
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def _encode(value: Any) -> tuple[str, str]:
    """把任意值编码成文本（对象转 JSON）。返回 (文本, 类型名)。"""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False), "json"
    if isinstance(value, bool):
        return ("true" if value else "false"), "bool"
    if value is None:
        return "null", "null"
    if isinstance(value, (int, float)):
        return str(value), "number"
    return str(value), "text"


def _decode(text: str, kind: str) -> Any:
    """按类型还原（JSON 失败就原样返回，不抛）。"""
    if kind == "json":
        try:
            return json.loads(text)
        except ValueError:
            return text
    if kind == "bool":
        return text == "true"
    if kind == "null":
        return None
    if kind == "number":
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


def _kind_of(text: str) -> str:
    """粗判存量值的类型（重新编码时用）。

    第 38 轮修正：原来**没有 number 分支**，于是 `set value=42`（写入时标 number）读回来被当
    `text`，`data.value` 变成字符串 "42"——**类型在往返中丢了**。判断顺序按 JSON 语义：
    bool/null（字面量）→ 对象/数组（JSON）→ 数字 → 文本。
    """
    stripped = text.strip()
    if stripped in {"true", "false"}:
        return "bool"
    if stripped == "null":
        return "null"
    if stripped.startswith(("{", "[")):
        try:
            json.loads(stripped)
            return "json"
        except ValueError:
            return "text"
    if _NUMBER_RE.match(stripped):
        return "number"
    return "text"


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def _get(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    key = R.env_text(params, "key", "name", default="").strip()
    if not key:
        return R.fail("store(get) 需要 key", next_='如 {"sub":"get","key":"todo"}')
    ns = _ns(params)
    with _session() as conn:
        row = conn.execute(
            "SELECT value, updated, expires FROM kv WHERE ns=? AND key=?", (ns, key)
        ).fetchone()
    if row is None:
        return R.fail(f"{ns}/{key} 不存在", next_='先 {"sub":"set","key":"…","value":…}；或 {"sub":"list"} 看有什么')
    value, updated, expires = row
    if expires and int(expires) <= _now():
        # 边界：TTL=1 表示"到 expires 这个时刻就失效"，所以用 <= 而不是 <。
        # 用严格小于是"晚 1 秒才过期"（第 38 轮实测：TTL 1s 的键在 T+1 整秒内仍可取到）。
        return R.fail(f"{ns}/{key} 已过期（TTL 到点）", next_='需要就重新 set；或 {"sub":"del"} 清掉')
    kind = _kind_of(value)
    decoded = _decode(value, kind)
    preview = value if len(value) <= 400 else value[:400] + "…"
    key_lines = [f"{ns}/{key}（{kind}, {len(value)} 字符, 更新于 {time.strftime('%m-%d %H:%M', time.localtime(int(updated)))}）"]
    if isinstance(decoded, (dict, list)):
        key_lines.append(f"值（JSON）：{preview}")
        return R.ok(f"取到 {ns}/{key}（JSON {type(decoded).__name__}）", key=key_lines, data={"value": decoded})
    key_lines.append(f"值：{preview}")
    return R.ok(f"取到 {ns}/{key}", key=key_lines, data={"value": decoded})


def _set(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    key = R.env_text(params, "key", "name", default="").strip()
    if not key:
        return R.fail("store(set) 需要 key", next_='如 {"sub":"set","key":"todo","value":{"a":1}}')
    if "value" in params:
        value = params["value"]
    elif params.get("text") not in (None, ""):
        value = params.get("text")
    else:
        return R.fail("store(set) 需要 value（对象/数组/字符串/数字均可）", next_='如 {"value":{"items":[1,2]}}')
    text, kind = _encode(value)
    if len(text) > MAX_VALUE:
        return R.fail(f"值过大（{len(text)} > {MAX_VALUE} 字符）", next_="拆成多条，或用 params.path 落文件（file.write）")
    ttl = safety.clamp_int(params.get("ttl"), 0, minimum=0, maximum=365 * 24 * 3600)
    now = _now()  # 只取一次时间：分两次取会在跨秒时算出 expires < updated
    expires = now + ttl if ttl else 0
    ns = _ns(params)
    with _session() as conn:
        conn.execute(
            "INSERT INTO kv (ns, key, value, updated, expires) VALUES (?,?,?,?,?) "
            "ON CONFLICT(ns, key) DO UPDATE SET value=excluded.value, updated=excluded.updated, expires=excluded.expires",
            (ns, key, text, now, expires),
        )
    tail = f"，TTL {ttl}s" if ttl else ""
    return R.ok(
        f"已写入 {ns}/{key}（{kind}, {len(text)} 字符{tail}）",
        key=[f"读回：{{\"sub\":\"get\",\"key\":\"{key}\"}}"],
        data={"ns": ns, "key": key, "kind": kind, "chars": len(text), "ttl": ttl},
    )


def _del(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    key = R.env_text(params, "key", "name", default="").strip()
    if not key:
        return R.fail("store(del) 需要 key", next_='如 {"sub":"del","key":"todo"}')
    ns = _ns(params)
    with _session() as conn:
        cursor = conn.execute("DELETE FROM kv WHERE ns=? AND key=?", (ns, key))
    if cursor.rowcount <= 0:
        return R.fail(f"{ns}/{key} 不存在（没删任何东西）", next_='用 {"sub":"list"} 确认键名')
    return R.ok(f"已删除 {ns}/{key}", data={"ns": ns, "key": key})


def _list(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    ns = _ns(params)
    prefix = str(params.get("prefix") or "").strip()
    limit = safety.clamp_int(params.get("limit"), 50, minimum=1, maximum=500)
    with _session() as conn:
        rows = conn.execute(
            "SELECT key, length(value), updated, expires FROM kv "
            "WHERE ns=? AND key LIKE ? ESCAPE '\\' AND (expires=0 OR expires>?) "
            "ORDER BY updated DESC LIMIT ?",
            (ns, _like_prefix(prefix), _now(), limit + 1),
        ).fetchall()
    if not rows:
        return R.ok(f"{ns} 下没有键（prefix={prefix or '全部'}）", next_='用 {"sub":"set"} 先写一个；stats 看各命名空间')
    shown = rows[:limit]
    table = R.table(
        ("键", "字符", "更新", "TTL"),
        [
            (row[0], row[1], time.strftime("%m-%d %H:%M", time.localtime(int(row[2]))),
             "永久" if not row[3] else time.strftime("%m-%d %H:%M", time.localtime(int(row[3]))))
            for row in shown
        ],
        max_rows=limit,
        max_col=28,
    )
    extra = f"，另有 {len(rows) - limit} 个" if len(rows) > limit else ""
    return R.ok(f"{ns} 下 {len(shown)} 个键{extra}", key=table, data={"ns": ns, "keys": [row[0] for row in shown]})


def _queue(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    ns = _ns(params)
    op = str(params.get("op") or params.get("mode") or "size").strip().lower()
    limit = safety.clamp_int(params.get("limit"), 5, minimum=1, maximum=100)
    with _session() as conn:
        if op == "push":
            if "payload" not in params and params.get("text") in (None, ""):
                return R.fail("queue(push) 需要 payload", next_='如 {"sub":"queue","op":"push","payload":{"url":"…"}}')
            payload = params.get("payload") if "payload" in params else params.get("text")
            text, kind = _encode(payload)
            if len(text) > MAX_VALUE:
                return R.fail(f"payload 过大（{len(text)} 字符）", next_="拆小或落文件")
            conn.execute("INSERT INTO queue (ns, payload, created) VALUES (?,?,?)", (ns, text, _now()))
            size = conn.execute("SELECT COUNT(*) FROM queue WHERE ns=?", (ns,)).fetchone()[0]
            return R.ok(f"入队 {ns}，当前长度 {size}", data={"ns": ns, "size": size, "kind": kind})
        if op in ("pop", "peek"):
            row = conn.execute(
                "SELECT id, payload, created FROM queue WHERE ns=? ORDER BY id LIMIT 1", (ns,)
            ).fetchone()
            if row is None:
                # 空队列 pop/peek 是**诚实失败**，不是成功：与 `get` 取不到键、`del` 删不到键一致。
                # 原来返回 ok，模型看到 ok=true 会以为"弹出了一条"，实际什么都没拿到（第 38 轮修）。
                return R.fail(
                    f"{ns} 队列为空（{'pop' if op == 'pop' else 'peek'} 没有取到任何项）",
                    next_='先 {"sub":"queue","op":"push","payload":…}；只想看长度用 op=size',
                )
            qid, text, created = row
            if op == "pop":
                conn.execute("DELETE FROM queue WHERE id=?", (qid,))
            value = _decode(text, _kind_of(text))
            size = conn.execute("SELECT COUNT(*) FROM queue WHERE ns=?", (ns,)).fetchone()[0]
            return R.ok(
                f"{'出队' if op == 'pop' else '查看'} #{qid}（剩余 {size}）",
                key=[f"payload：{R.clip(text, 300)}"],
                data={"ns": ns, "id": qid, "payload": value, "size": size, "created": int(created)},
            )
        if op in ("size", "count"):
            size = conn.execute("SELECT COUNT(*) FROM queue WHERE ns=?", (ns,)).fetchone()[0]
            rows = conn.execute(
                "SELECT id, payload FROM queue WHERE ns=? ORDER BY id LIMIT ?", (ns, limit)
            ).fetchall()
            key = [f"队列 {ns}：{size} 项"] + [f"#{row[0]} {R.clip(row[1], 80)}" for row in rows]
            return R.ok(f"队列 {ns} 长度 {size}", key=key, data={"ns": ns, "size": size})
        if op == "clear":
            if not R.env_flag(params, "confirm"):
                count = conn.execute("SELECT COUNT(*) FROM queue WHERE ns=?", (ns,)).fetchone()[0]
                return R.fail(f"未确认：队列 {ns} 有 {count} 项，清空需 confirm=true", next_='加 "confirm":true 再调')
            cursor = conn.execute("DELETE FROM queue WHERE ns=?", (ns,))
            return R.ok(f"已清空队列 {ns}（{cursor.rowcount} 项）", data={"ns": ns, "removed": cursor.rowcount})
    return R.fail(f"queue 不认识 op={op!r}", next_="op 用 push/pop/peek/size/clear", key=["可用 op：push pop peek size clear"])


def _counter(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    ns = _ns(params)
    name = str(params.get("name") or params.get("key") or "default").strip() or "default"
    op = str(params.get("op") or params.get("mode") or "incr").strip().lower()
    delta = safety.clamp_int(params.get("delta"), 1, minimum=-10**9, maximum=10**9)
    with _session() as conn:
        row = conn.execute("SELECT value FROM counter WHERE ns=? AND name=?", (ns, name)).fetchone()
        current = int(row[0]) if row else 0
        if op in ("read", "get", "peek"):
            return R.ok(f"计数器 {ns}/{name} = {current}", data={"ns": ns, "name": name, "value": current})
        if op == "set":
            conn.execute(
                "INSERT INTO counter (ns, name, value) VALUES (?,?,?) "
                "ON CONFLICT(ns, name) DO UPDATE SET value=excluded.value",
                (ns, name, delta),
            )
            return R.ok(f"计数器 {ns}/{name} 设为 {delta}", data={"ns": ns, "name": name, "value": delta})
        if op in ("incr", "add", "reset"):
            step = 0 if op == "reset" else delta
            value = current + step
            conn.execute(
                "INSERT INTO counter (ns, name, value) VALUES (?,?,?) "
                "ON CONFLICT(ns, name) DO UPDATE SET value=excluded.value",
                (ns, name, value),
            )
            return R.ok(f"计数器 {ns}/{name} = {value}（{current} {'+' if step >= 0 else ''}{step}）",
                        data={"ns": ns, "name": name, "value": value, "delta": step})
    return R.fail(f"counter 不认识 op={op!r}", next_="op 用 incr/read/set/reset")


def _stats(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    with _session() as conn:
        kv_rows = conn.execute("SELECT ns, COUNT(*), SUM(length(value)) FROM kv GROUP BY ns ORDER BY 2 DESC").fetchall()
        queue_rows = conn.execute("SELECT ns, COUNT(*) FROM queue GROUP BY ns ORDER BY 2 DESC").fetchall()
        counter_rows = conn.execute("SELECT ns, COUNT(*) FROM counter GROUP BY ns").fetchall()
    path = _db_path()
    size = path.stat().st_size if path.exists() else 0
    table = R.table(
        ("命名空间", "键", "队列", "计数器"),
        [
            (ns, kv_count, dict(queue_rows).get(ns, 0), dict(counter_rows).get(ns, 0))
            for ns, kv_count, _chars in kv_rows
        ],
        max_rows=12,
    ) or ["（空库）"]
    total_keys = sum(row[1] for row in kv_rows)
    return R.ok(
        f"store：{len(kv_rows)} 个命名空间 / {total_keys} 个键 / 库 {R.size(size)}",
        key=table,
        data={
            "db": str(path),
            "size_bytes": size,
            "namespaces": [{"ns": row[0], "keys": row[1], "chars": int(row[2] or 0)} for row in kv_rows],
            "queue": [{"ns": row[0], "size": row[1]} for row in queue_rows],
            "counter": [{"ns": row[0], "count": row[1]} for row in counter_rows],
        },
    )


def _clear(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    ns = _ns(params)
    if not R.env_flag(params, "confirm"):
        with _session() as conn:
            keys = conn.execute("SELECT COUNT(*) FROM kv WHERE ns=?", (ns,)).fetchone()[0]
        return R.fail(f"未确认：{ns} 有 {keys} 个键，清空需 confirm=true", next_='加 "confirm":true 再调（不可撤销）')
    with _session() as conn:
        kv = conn.execute("DELETE FROM kv WHERE ns=?", (ns,)).rowcount
        queue = conn.execute("DELETE FROM queue WHERE ns=?", (ns,)).rowcount
        counter = conn.execute("DELETE FROM counter WHERE ns=?", (ns,)).rowcount
    return R.ok(f"已清空 {ns}：键 {kv} / 队列 {queue} / 计数器 {counter}",
                data={"ns": ns, "kv": kv, "queue": queue, "counter": counter})


_SUB = {
    "get": _get,
    "set": _set,
    "del": _del,
    "list": _list,
    "queue": _queue,
    "counter": _counter,
    "stats": _stats,
    "clear": _clear,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """store 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:  # 注册表已拦住，双保险
        return R.fail(f"store 不支持 {sub}", next_="可用 sub：" + " ".join(_SUB), key=[f"如 {{\"sub\":\"{SPEC.default_sub}\"}}"])
    return handler(task, params or {}, budget)
