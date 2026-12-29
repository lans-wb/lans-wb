"""dah/kit/bankops.py — 工具银行（toolbank）：把「一次性自造工具」固化成「下次直接能调的工具」。

## 为什么要有这一层

模型干活时的真实形态是：**临时造工具**。写个几十行脚本、串一条 flow、跑一次、拿到结果、
然后丢掉。下次遇到同类任务，从零再写一遍——这就是重复劳动与 token 浪费的根源。

DAH 的其他 action 都是「一次做完一件事」；缺的是**把做过的事变成能力**的那一环。
本模块补的就是这一环：沉淀 → 参数化 → 复用 → 统计 → 晋升。

## 两类工具（都能**不重启 DSH** 就生效）

1. `kind=recipe`：**声明式配方**。就是一条 `flow` 步骤链 + 参数契约。
   执行时把参数填进步骤，交给 `flowops.run()` 跑（复用 flow 的变量传递/失败即停/预算均分）。
   安全边界与 flow 完全一致：只能调 DAH 自己的 action，不碰 shell，≤12 步，禁止递归。

2. `kind=script`：**沉淀脚本**。模型写的 `.py` 存进工具银行，声明参数与 argv 模板，
   下次按声明调用（`script` 执行走 `code run`，仍然受白名单与工作目录约束）。

为什么强调「不重启」：DAH 是常驻 stdio MCP 进程，**改 Python 源码要重启 DSH 才生效**。
但工具银行的工具是**数据**（`data/toolbank/*.json`），每次调用按目录 mtime 重载，
所以新存的工具下一次调用就能用——这是本模块最重要的工程性质，也是它值得存在的原因。

## 存储布局

    data/toolbank/<name>.json     一个工具一个文件（可手改、可 diff、可进 git）
    data/toolbank/_candidates.jsonl  候选记录（模型写的脚本，按内容 sha 去重计数）

## 诚实边界（不是缺陷）

- 配方里的 `${arg}` 会被 flow 的变量语法解释：**参数值本身含 `$` 变量写法**时可能被误替换，
  结果里会给出提示，不会静默出错。
- `script` 类工具**不会**自动获得沙箱之外的权限：仍然只能写在 CWD/DATA_DIR/workspace 内。
- 工具不会被自动创建：`note` 只记录候选，`save` 必须由调用方显式给出步骤或脚本，
  避免「自动攒一堆没人验证过的工具」。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import paths
from . import result as R
from .spec import Spec, Sub

# ---------------------------------------------------------------------------
# 声明
# ---------------------------------------------------------------------------
SPEC = Spec(
    name="bank",
    subs=(
        Sub("list", "已沉淀的自造工具清单（状态/使用次数/成功率）", "query?, limit?"),
        Sub("show", "看一个工具的完整定义（参数契约/步骤/统计）", "name"),
        Sub("save", "把一条 flow 步骤链沉淀成可复用配方工具", "name, steps, title?, when?, params?, kind?"),
        Sub("run", "执行工具（name+args，或只给 task 自动匹配）；磁盘更新即生效，无需重启", "name?, task?, args?, budget?"),
        Sub("note", "记录一个「自造工具候选」（模型刚写的脚本，供之后沉淀）", "path, task?, ok?"),
        Sub("candidates", "看还没沉淀的候选脚本（同内容重复越多越该沉淀）", "limit?"),
        Sub("promote", "把工具标为 stable：进入自动匹配候选与 help 提示", "name"),
        Sub("remove", "删除工具（进 data/trash，可用 confirm=false 预演）", "name, confirm?"),
        Sub("stats", "工具银行统计（按状态/使用量）", ""),
    ),
    when="自造工具沉淀与复用：一次性脚本/流水线固化成下次直接能调的工具",
    args="sub?, name?, steps?, params?, kind?, task?, args?, path?, limit?, confirm?",
    example='{"action":"bank","params":{"sub":"list"}}',
    keywords={
        "工具银行": 3, "沉淀": 3, "自造工具": 3, "固化": 3, "复用": 2, "配方": 3,
        "工具库": 3, "存成工具": 3, "做成工具": 3, "记住这个脚本": 3, "下次直接用": 3,
        "工具候选": 3, "我的工具": 3, "可学习": 2, "工具沉淀": 3, "脚本沉淀": 3,
    },
    module=__name__,
    cost="fast",
    safety=("fs:write",),
    notes="配方执行复用 flow（≤12 步、只调 DAH action、不碰 shell）；script 类受 code run 白名单约束",
)

#: 工具名规范：小写字母开头，允许数字/下划线/连字符（同时是文件名，必须防路径穿越）
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")

#: 配方里允许的工具种类
KINDS = ("recipe", "script")

#: 工具状态：draft=刚沉淀待验证；stable=已验证可自动匹配；broken=最近连续失败
STATUSES = ("draft", "stable", "broken")

#: 单条配方最多步数（与 flow 一致；超过就不是「一次做完」，是没拆好）
MAX_STEPS = 12

#: 命名参数占位符：`${name}` / `${name.field}`（只认配方参数，不碰 flow 的 `$out` 写法）
_ARG_RE = re.compile(r"\$\{([A-Za-z_][\w.\-]*)\}")

#: 自动匹配的最低分词命中数（1 个词太容易误匹配，2 个才开始可信）
MATCH_MIN_HITS = 2


# ---------------------------------------------------------------------------
# 存储（目录 mtime 缓存 = 新增工具下一次调用即生效）
# ---------------------------------------------------------------------------
_CACHE: dict[str, Any] = {"stamp": None, "tools": {}}


def bank_dir() -> Path:
    """工具银行目录（落在 DATA_DIR 下，受既有写权限约束）。"""
    return Path(paths.DATA_DIR) / "toolbank"


def _dir_stamp(directory: Path) -> tuple[Any, ...] | None:
    """目录指纹：mtime + 文件清单。目录里增删文件时 mtime 会变，据此失效缓存。"""
    try:
        stat = directory.stat()
    except OSError:
        return None
    try:
        names = tuple(sorted(p.name for p in directory.glob("*.json")))
    except OSError:
        names = ()
    return (stat.st_mtime_ns, names)


def _read_tool(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    name = str(data.get("name") or "")
    if not NAME_RE.match(name):
        return None
    data.setdefault("kind", "recipe")
    data.setdefault("status", "draft")
    data.setdefault("stats", {})
    return data


def tools(refresh: bool = False) -> dict[str, dict[str, Any]]:
    """全部工具（按目录指纹缓存；新增/改动文件下一次调用就能看到）。"""
    directory = bank_dir()
    stamp = _dir_stamp(directory)
    if refresh or _CACHE["stamp"] != stamp:
        found: dict[str, dict[str, Any]] = {}
        if directory.is_dir():
            for path in sorted(directory.glob("*.json")):
                item = _read_tool(path)
                if item is not None:
                    found[str(item["name"])] = item
        _CACHE["tools"] = found
        _CACHE["stamp"] = stamp
    return dict(_CACHE["tools"])


def get_tool(name: str) -> dict[str, Any] | None:
    return tools().get(str(name or "").strip())


def _save_tool(item: dict[str, Any]) -> Path:
    directory = bank_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{item['name']}.json"
    payload = json.dumps(item, ensure_ascii=False, indent=2, sort_keys=False)
    path.write_text(payload + "\n", encoding="utf-8")
    _CACHE["stamp"] = None  # 强制下一次重载
    return path


# ---------------------------------------------------------------------------
# 候选记录（模型写的脚本 → 待沉淀）
# ---------------------------------------------------------------------------
def _candidate_log() -> Path:
    return bank_dir() / "_candidates.jsonl"


def note_candidate(path: Any, task: str = "", ok: bool = True) -> dict[str, Any]:
    """记录一个候选脚本（按文件内容 sha 去重）。失败静默——绝不影响主流程。"""
    try:
        target = Path(str(path or "").strip())
        if not target.is_file():
            return {}
        raw = target.read_bytes()
        if not raw:
            return {}
        sha = hashlib.sha256(raw).hexdigest()[:16]
        entry = {
            "sha": sha,
            "path": str(target),
            "bytes": len(raw),
            "task": R.clip(task, 120),
            "ok": bool(ok),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        log = _candidate_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry
    except Exception:  # noqa: BLE001 - 记录候选是旁路，永不影响主流程
        return {}


def candidates(limit: int = 10) -> list[dict[str, Any]]:
    """按 sha 聚合候选：次数多的排前面（重复写同一个脚本 = 最该沉淀的信号）。"""
    log = _candidate_log()
    if not log.is_file():
        return []
    seen: dict[str, dict[str, Any]] = {}
    try:
        with log.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                sha = str(entry.get("sha") or "")
                if not sha:
                    continue
                slot = seen.setdefault(
                    sha,
                    {
                        "sha": sha,
                        "path": entry.get("path", ""),
                        "bytes": entry.get("bytes", 0),
                        "count": 0,
                        "ok": 0,
                        "task": entry.get("task", ""),
                        "first": entry.get("ts", ""),
                        "last": entry.get("ts", ""),
                    },
                )
                slot["count"] += 1
                slot["ok"] += 1 if entry.get("ok") else 0
                slot["last"] = entry.get("ts") or slot["last"]
                if not slot["task"] and entry.get("task"):
                    slot["task"] = entry["task"]
    except OSError:
        return []
    rows = sorted(seen.values(), key=lambda r: (-r["count"], r["path"]))
    return rows[: max(0, int(limit))]


# ---------------------------------------------------------------------------
# 配方校验与参数填充
# ---------------------------------------------------------------------------
def _step_out_names(steps: Iterable[Mapping[str, Any]]) -> set[str]:
    """步骤导出的变量名（`out`/`as`/`save` 都当导出名，兼容 flow 的习惯写法）。"""
    names: set[str] = set()
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        for key in ("out", "as", "save"):
            value = step.get(key)
            if isinstance(value, str) and value.strip():
                names.add(value.strip())
    return names


def _iter_strings(node: Any) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for value in node.values():
            yield from _iter_strings(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _iter_strings(value)


def _referenced_names(steps: Iterable[Mapping[str, Any]]) -> list[str]:
    """配方里引用的 `${名字}` 头集合（用于校验参数契约是否覆盖）。"""
    heads: set[str] = set()
    for text in _iter_strings(list(steps)):
        for match in _ARG_RE.finditer(text):
            heads.add(match.group(1).split(".")[0])
    return sorted(heads)


def validate_recipe(steps: Any, declared: Iterable[str] = ()) -> list[str]:
    """校验一条配方；返回问题清单（空=合规）。

    「参数契约」的判据：配方里引用的每个 `${name}` 必须**要么**由调用方声明
    （`params` 里列出来），**要么**由前面某一步的 `out` 产出。否则这条配方注定
    在运行时少参数——与其运行时才炸，不如沉淀时就拒绝。
    """
    problems: list[str] = []
    if not isinstance(steps, list):
        return [f"steps 必须是数组（收到 {type(steps).__name__}）"]
    if not steps:
        return ["steps 不能为空"]
    if len(steps) > MAX_STEPS:
        problems.append(f"steps {len(steps)} 步超过上限 {MAX_STEPS}（这已经不是「一次做完」了）")

    outs = _step_out_names([s for s in steps if isinstance(s, Mapping)])
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, Mapping):
            problems.append(f"第 {index} 步不是对象")
            continue
        action = str(step.get("action") or "").strip()
        if not action:
            problems.append(f"第 {index} 步缺 action")
            continue
        if action == "bank":
            problems.append(f"第 {index} 步递归调用 bank（禁止：会让工具无限套娃）")
        params = step.get("params")
        if params is not None and not isinstance(params, Mapping):
            problems.append(f"第 {index} 步的 params 必须是对象")

    declared_set = {str(name) for name in declared}
    missing = [
        name
        for name in _referenced_names([s for s in steps if isinstance(s, Mapping)])
        if name not in declared_set and name not in outs
    ]
    if missing:
        problems.append(
            "这些变量既没在 params 里声明、也没有上游步骤产出："
            + "、".join(missing[:6])
            + "（补进 params 声明，或给上游步骤加 out）"
        )
    return problems


def _substitute(
    node: Any,
    args: Mapping[str, Any],
    used: set[str],
    missing: set[str],
    deferred: frozenset[str] | set[str] = frozenset(),
) -> Any:
    """把 `${name}` 填成实参；整串占位符保留原类型（int/bool 不被转成字符串）。

    `deferred` 是**由上游步骤 `out` 产出的名字**：这些留给 flow 在运行时替换，
    这里原样保留、也**不记 missing**（否则每个正常配方都会被误报"少参数"）。
    """
    if isinstance(node, str):
        whole = _ARG_RE.fullmatch(node)
        if whole is not None:
            head = whole.group(1).split(".")[0]
            if head in args:
                used.add(head)
                return args[head]
            if head not in deferred:
                missing.add(head)
            return node

        def _rep(match: "re.Match[str]") -> str:
            head = match.group(1).split(".")[0]
            if head in args:
                used.add(head)
                return str(args[head])
            if head not in deferred:
                missing.add(head)
            return match.group(0)

        return _ARG_RE.sub(_rep, node)
    if isinstance(node, Mapping):
        return {
            str(k): _substitute(v, args, used, missing, deferred) for k, v in node.items()
        }
    if isinstance(node, list):
        return [_substitute(v, args, used, missing, deferred) for v in node]
    return node


#: 参数值里出现 flow 变量写法时的提示（会与 flow 的 `$name` 语法撞车）
_FLOW_VAR_WARN = re.compile(r"\$\{[A-Za-z_]|\$[A-Za-z_][\w.\-]*")


def prepare_steps(steps: Any, args: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """把实参填进配方步骤，返回 (materialized_steps, used, missing)。

    `missing` **只统计该由调用方提供却没提供的参数**——上游 `out` 产出的名字交给
    flow 运行时替换，不算缺参数。
    """
    outs = _step_out_names([s for s in (steps or []) if isinstance(s, Mapping)])
    used: set[str] = set()
    missing: set[str] = set()
    materialized = _substitute(list(steps or []), dict(args or {}), used, missing, outs)
    clean = [step for step in materialized if isinstance(step, dict)]
    return clean, sorted(used), sorted(missing - set(args))


# ---------------------------------------------------------------------------
# 自动匹配（按 task 文本找工具）
# ---------------------------------------------------------------------------
def _tool_words(item: Mapping[str, Any]) -> set[str]:
    """工具的可匹配词：when 关键词 + 标题分词（小写）。"""
    words: set[str] = set()
    when = item.get("when")
    if isinstance(when, str):
        words.update(part for part in re.split(r"[\s,，、/]+", when.lower()) if part)
    elif isinstance(when, (list, tuple)):
        words.update(str(part).strip().lower() for part in when if str(part).strip())
    title = str(item.get("title") or "").lower()
    words.update(part for part in re.split(r"[\s,，、/]+", title) if part)
    return {word for word in words if len(word) >= 2}


def match(task: str, limit: int = 3) -> list[tuple[str, int]]:
    """按任务文本匹配已沉淀工具；只返回稳定工具（draft 不参与自动匹配，避免半成品误导）。"""
    text = str(task or "").strip().lower()
    if not text:
        return []
    scored: list[tuple[str, int]] = []
    for name, item in tools().items():
        if str(item.get("status")) != "stable":
            continue
        hits = sum(1 for word in _tool_words(item) if word in text)
        if hits >= MATCH_MIN_HITS:
            scored.append((name, hits))
    scored.sort(key=lambda pair: (-pair[1], pair[0]))
    return scored[: max(0, int(limit))]


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------
def _as_int(value: Any, default: int, *, minimum: int = 0, maximum: int = 1000) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _as_obj(value: Any, *, key: str = "args") -> tuple[dict[str, Any], str]:
    """把 args 解析成对象：支持 dict 与 JSON 字符串（模型常传字符串）。"""
    if value is None or value == "":
        return {}, ""
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}, ""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            return {}, f'{key} 不是合法 JSON：{exc}（示例：{{"path":"a.csv"}}）'
        if isinstance(parsed, Mapping):
            return {str(k): v for k, v in parsed.items()}, ""
        return {}, f"{key} JSON 必须是对象（收到 {type(parsed).__name__}）"
    return {}, f"{key} 必须是对象（收到 {type(value).__name__}）"


def _when_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    return [part for part in re.split(r"[\s,，、/]+", text) if part]


# ---------------------------------------------------------------------------
# 子命令实现
# ---------------------------------------------------------------------------
def _row(name: str, item: Mapping[str, Any]) -> str:
    stats = item.get("stats") if isinstance(item.get("stats"), Mapping) else {}
    uses = _as_int(stats.get("uses"), 0, maximum=10**9)
    wins = _as_int(stats.get("ok"), 0, maximum=10**9)
    rate = f"{wins / uses * 100:.0f}%" if uses else "—"
    status = str(item.get("status") or "draft")
    kind = str(item.get("kind") or "recipe")
    title = R.clip(item.get("title") or "", 40)
    return f"{name} [{status}/{kind}] 用 {uses} 次 成功 {rate} — {title}"


def _sub_list(params: Mapping[str, Any]) -> dict[str, Any]:
    query = str(params.get("query") or "").strip().lower()
    limit = _as_int(params.get("limit"), 20)
    found = tools()
    if not found:
        return R.ok(
            "工具银行还是空的（0 个工具）",
            key=["沉淀第一条：dah action=bank sub=save name=<名> steps=[…]",
                 "先看有没有候选脚本：dah action=bank sub=candidates"],
            data={"count": 0, "tools": []},
        )
    rows = [item for item in found.values()
            if not query or query in " ".join([str(item.get("name")), str(item.get("title")),
                                               str(item.get("when")), str(item.get("kind"))]).lower()]
    rows.sort(key=lambda item: (-_as_int((item.get("stats") or {}).get("uses"), 0, maximum=10**9),
                                str(item.get("name"))))
    shown = rows[:limit]
    lines = [_row(str(item["name"]), item) for item in shown]
    if len(rows) > len(shown):
        lines.append(f"…另有 {len(rows) - len(shown)} 个未显示（limit 调大或 query 过滤）")
    stable = sum(1 for item in found.values() if item.get("status") == "stable")
    return R.ok(
        f"工具银行 {len(found)} 个工具（stable {stable} 个），当前显示 {len(shown)} 个",
        key=lines,
        evidence=[f"目录：{bank_dir()}"],
        next_=(f"执行：dah action=bank sub=run name={shown[0]['name']}" if shown else ""),
        data={"count": len(found), "stable": stable, "tools": [str(i["name"]) for i in shown]},
    )


def _missing_name(extra: str) -> dict[str, Any]:
    """没给 name 时的统一失败：必须是「缺参数」而不是「没有这个工具」。

    区别很重要：前者模型补个参数就好，后者会让它以为工具消失了。
    （`data/audit_coverage.py` 也是按「缺/需要/必须」这类词判定失败是否可归因。）
    """
    known = sorted(tools())
    return R.fail(
        f"缺参数 name（{extra}）",
        key=[f"现有工具：{'、'.join(known[:12])}" if known else "工具银行现在是空的"],
        next_="先 dah action=bank sub=list 看清单，再把 name 传进来",
    )


def _sub_show(params: Mapping[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "").strip()
    if not name:
        return _missing_name("要看哪个工具的完整定义")
    item = get_tool(name)
    if item is None:
        known = sorted(tools())
        return R.fail(
            f"没有这个工具：{name}",
            key=[f"现有：{'、'.join(known[:12])}" if known else "工具银行是空的"],
            next_="dah action=bank sub=list 看清单",
        )
    stats = item.get("stats") if isinstance(item.get("stats"), Mapping) else {}
    lines = [
        f"标题：{item.get('title') or '（无）'}",
        f"种类/状态：{item.get('kind')}/{item.get('status')}",
        f"何时用：{item.get('when') or '（无）'}",
        f"参数契约：{json.dumps(item.get('params') or {}, ensure_ascii=False)}",
        f"统计：用 {stats.get('uses', 0)} 次 / 成功 {stats.get('ok', 0)} / 失败 {stats.get('fail', 0)}",
    ]
    steps = item.get("steps")
    if isinstance(steps, list):
        lines.append(f"步骤 {len(steps)} 步：")
        for index, step in enumerate(steps, start=1):
            if isinstance(step, Mapping):
                action = step.get("action")
                sub = step.get("sub") or ""
                out = step.get("out") or step.get("as") or ""
                tag = f"{action}.{sub}" if sub else str(action)
                lines.append(f"  {index}. {tag}" + (f" → {out}" if out else ""))
    script = str(item.get("script") or "")
    if script:
        lines.append(f"脚本：{script}")
    return R.ok(
        f"工具 {name}：{R.clip(item.get('title') or '', 60)}",
        key=lines,
        next_=f"dah action=bank sub=run name={name} args={{…}}",
        data={"tool": name, "kind": item.get("kind"), "status": item.get("status")},
    )


def _sub_save(params: Mapping[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "").strip().lower()
    if not NAME_RE.match(name):
        return R.fail(
            f"工具名不合法：{name or '（空）'}",
            next_="名字用小写字母开头，只能含小写字母/数字/下划线/连字符，2~40 字（如 csv-dedupe）",
        )
    kind = str(params.get("kind") or "recipe").strip().lower()
    if kind not in KINDS:
        return R.fail(f"kind 只能是 {'/'.join(KINDS)}（收到 {kind}）",
                      next_='不传 kind 默认 recipe；沉淀脚本用 {"kind":"script","script":"路径"}')
    declared = params.get("params")
    if declared is not None and not isinstance(declared, Mapping):
        return R.fail("params 必须是对象（参数名 → 说明/默认值）",
                      next_='如 {"params":{"path":{"desc":"CSV 路径","required":true}}}')

    existing = get_tool(name)
    if existing is not None and not params.get("overwrite"):
        return R.fail(
            f"工具 {name} 已存在（用 {existing.get('stats', {}).get('uses', 0)} 次）",
            key=[f"当前：{R.clip(existing.get('title') or '', 60)}"],
            next_="换一个 name，或传 overwrite=true 覆盖（会丢失旧统计）",
        )

    item: dict[str, Any] = {
        "name": name,
        "title": str(params.get("title") or name).strip()[:120],
        "when": _when_list(params.get("when")),
        "kind": kind,
        "status": "draft",
        "params": dict(declared or {}),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": str(params.get("source") or "model"),
        "stats": {"uses": 0, "ok": 0, "fail": 0, "last_used": "", "last_error": ""},
    }

    if kind == "recipe":
        steps = params.get("steps")
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except ValueError as exc:
                return R.fail(f"steps 不是合法 JSON：{exc}",
                              next_='传数组：{"steps":[{"action":"sys","sub":"info"}]}')
        problems = validate_recipe(steps, list((declared or {}).keys()))
        if problems:
            return R.fail(
                f"配方校验没过（{len(problems)} 个问题）",
                key=problems[:6],
                next_="按上面逐条改；参数用 ${名字} 引用，并在 params 里声明同名参数",
            )
        item["steps"] = steps
    else:
        script = str(params.get("script") or params.get("path") or "").strip()
        if not script:
            return R.fail("kind=script 需要 script（.py 路径）",
                          next_='如 {"kind":"script","script":"scripts/fix_csv.py","params":{…}}')
        target = Path(script)
        if not target.is_file():
            return R.fail(f"脚本不存在：{script}",
                          next_="先 code write 写出来，或换成仓库内的相对路径")
        if target.suffix.lower() not in (".py", ".ps1", ".bat", ".cmd"):
            return R.fail(f"脚本类型不支持：{target.suffix or '（无扩展名）'}",
                          next_="支持 .py（code run）/.ps1/.bat/.cmd（sys exec）")
        item["script"] = str(target)
        item["argv_template"] = _when_list(params.get("argv"))

    path = _save_tool(item)
    return R.ok(
        f"已沉淀工具 {name}（{kind}）",
        key=[
            f"文件：{R.rel(path)}",
            f"状态：draft（先用几次验证，再 sub=promote 升 stable 才会被自动匹配）",
            f"参数契约：{', '.join(item['params'].keys()) or '（无）'}",
        ],
        next_=f"试跑：dah action=bank sub=run name={name}"
        + (f' args={json.dumps({k: "…" for k in list(item["params"])[:2]}, ensure_ascii=False)}'
           if item["params"] else ""),
        data={"name": name, "kind": kind, "path": str(path)},
    )


def _run_script(
    item: Mapping[str, Any],
    args: Mapping[str, Any],
    task: str,
    budget: int,
    timeout: int = 120,
) -> dict[str, Any]:
    """执行 script 类工具：按参数契约顺序拼 argv，走 `codeops.run_script`。

    根目录取脚本所在目录、路径只传文件名——这样 `resolve_in_root` 一定不会越界，
    脚本工具也就不会变成「绕过工作目录限制」的后门。
    """
    script = str(item.get("script") or "")
    target = Path(script)
    if not target.is_file():
        return R.fail(
            f"工具 {item.get('name')} 的脚本已不存在：{script}",
            next_="重新沉淀（sub=save overwrite=true），或 sub=remove 删掉这个工具",
        )
    try:
        from .. import codeops  # type: ignore
    except Exception as exc:  # noqa: BLE001 - 缺模块时如实降级
        return R.fail(
            f"脚本执行需要 codeops（当前环境缺模块：{type(exc).__name__}）",
            key=[f"脚本：{script}"],
            next_="用 action=code sub=run 手动跑这个脚本",
        )

    declared = item.get("params") if isinstance(item.get("params"), Mapping) else {}
    argv: list[str] = [str(args[key]) for key in declared if key in args]
    leftover = {key: value for key, value in (args or {}).items() if key not in declared}
    argv.extend(f"--{key}={value}" for key, value in leftover.items())

    try:
        raw = codeops.run_script(target.parent, target.name, args=argv, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return R.fail(
            f"脚本执行异常：{type(exc).__name__}: {exc}",
            key=[f"脚本：{script}"],
            next_="单独用 action=code sub=run 复现，看清报错再改工具定义",
        )

    exit_code = raw.get("exit_code")
    ok = bool(raw.get("ok"))
    note = str(raw.get("note") or "")
    stdout = str(raw.get("stdout_tail") or "")
    stderr = str(raw.get("stderr_tail") or "")
    lines = [f"exit={exit_code}" + (f" note={note}" if note else "")]
    tail = (stdout or stderr).strip().splitlines()
    lines.extend(tail[-6:])
    if not ok:
        return R.fail(
            f"脚本工具 {item.get('name')} 退出码 {exit_code}" + (f"（{note}）" if note else ""),
            key=lines,
            next_="先单独复现这个脚本：action=code sub=run path=<脚本>；修好后再跑工具",
            data={"exit_code": exit_code, "script": script},
        )
    return R.ok(
        f"脚本工具 {item.get('name')} 执行成功（exit=0）",
        key=lines,
        data={"exit_code": exit_code, "script": script},
    )


def _args_hint(name: str, keys: list[str]) -> str:
    """「还缺这些参数」时给出的可直接复制的下一步命令。"""
    example = json.dumps({key: "…" for key in keys}, ensure_ascii=False)
    return f"dah action=bank sub=run name={name} args={example}"


def _sub_run(params: Mapping[str, Any], task: str, budget: int) -> dict[str, Any]:
    name = str(params.get("name") or "").strip()
    args, why = _as_obj(params.get("args") or params.get("inputs") or params.get("values"))
    if why:
        return R.fail(why, next_='args 传对象：{"path":"a.csv"}')

    if name:
        item = get_tool(name)
        if item is None:
            known = sorted(tools())
            return R.fail(f"没有这个工具：{name}",
                          key=[f"现有：{'、'.join(known[:12])}" if known else "工具银行是空的"],
                          next_="dah action=bank sub=list 看清单")
    else:
        # task 既可能在顶层（保留字段），也可能被模型塞进 params 里——两处都认。
        text = str(task or params.get("task") or params.get("query") or "").strip()
        if not text:
            stable = [n for n, i in tools().items() if i.get("status") == "stable"]
            return R.fail(
                "缺参数：name 或 task 必须给一个（要跑哪个工具？）",
                key=[f"stable 工具：{'、'.join(stable[:10])}" if stable else "还没有 stable 工具（sub=promote 升级）"],
                next_="传 name=<工具名>，或传 task=<同类任务描述> 让它自动匹配；先 sub=list 看清单",
            )
        ranked = match(text) if text else []
        if not ranked:
            stable = [n for n, i in tools().items() if i.get("status") == "stable"]
            return R.fail(
                f"没匹配到稳定工具：{R.clip(text, 60)}",
                key=[f"stable 工具：{'、'.join(stable[:10])}" if stable else "还没有 stable 工具（sub=promote 升级）"],
                next_="显式传 name，或先 sub=list；新工具默认 draft 不参与自动匹配",
            )
        name = ranked[0][0]
        item = get_tool(name) or {}

    kind = str(item.get("kind") or "recipe")
    declared = item.get("params") if isinstance(item.get("params"), Mapping) else {}
    required = [
        key for key, spec in declared.items()
        if isinstance(spec, Mapping) and spec.get("required")
    ]
    absent = [key for key in required if key not in args]
    if absent:
        return R.fail(
            f"工具 {name} 缺必填参数：{'、'.join(absent)}",
            key=[f"参数契约：{json.dumps(declared, ensure_ascii=False)}"],
            next_=_args_hint(name, absent),
        )

    started = time.perf_counter()
    used: list[str] = []
    if kind == "script":
        timeout = _as_int(params.get("timeout"), 120, minimum=5, maximum=900)
        result = _run_script(item, args, task, budget, timeout=timeout)
    else:
        steps, used, missing = prepare_steps(item.get("steps"), args)
        if missing:
            return R.fail(
                f"工具 {name} 少参数：{'、'.join(missing)}",
                key=[f"已填：{'、'.join(used) or '（无）'}",
                     f"参数契约：{json.dumps(declared, ensure_ascii=False)}"],
                next_=_args_hint(name, missing),
            )
        from . import flowops  # 局部导入：避免 kit 初始化顺序问题

        result = flowops.run("run", task, {"steps": steps}, budget)

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    # 统计回写（旁路失败不影响结果）
    try:
        fresh = get_tool(name) or dict(item)
        stats = dict(fresh.get("stats") or {})
        stats["uses"] = _as_int(stats.get("uses"), 0, maximum=10**9) + 1
        if result.get("ok"):
            stats["ok"] = _as_int(stats.get("ok"), 0, maximum=10**9) + 1
            if str(fresh.get("status")) == "broken":
                fresh["status"] = "draft"
        else:
            stats["fail"] = _as_int(stats.get("fail"), 0, maximum=10**9) + 1
            stats["last_error"] = R.clip(result.get("conclusion") or "", 120)
            if stats["fail"] >= 2:
                fresh["status"] = "broken"
        stats["last_used"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        fresh["stats"] = stats
        _save_tool(fresh)
    except Exception:  # noqa: BLE001 - 统计是旁路
        pass

    if not isinstance(result, Mapping):
        result = R.ok(str(result))
    payload = dict(result)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    steps = data.get("steps") if isinstance(data.get("steps"), list) else []
    head = f"工具 {name}（{kind}，{elapsed_ms:.0f}ms）"

    if kind == "recipe" and steps:
        # 配方底层是 flow，flow 的默认呈现是「N 步全部完成」——对工具调用者没用。
        # 工具要交的是**末步结论**（那才是答案），步骤结论只作证据。
        lines: list[str] = []
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            tag = str(step.get("action") or "")
            if step.get("sub"):
                tag += "." + str(step["sub"])
            mark = "✓" if step.get("ok") else "✗"
            lines.append(
                f"{mark} {step.get('step')}.{tag}：{R.clip(step.get('conclusion') or '', 110)}"
            )
        last = steps[-1] if isinstance(steps[-1], Mapping) else {}
        answer = R.clip(last.get("conclusion") or "", 140)
        payload["conclusion"] = f"{head} → {answer}" if answer else head
        if len(lines) > 6:
            payload["key"] = lines[:6] + [f"…另有 {len(lines) - 6} 步（sub=show 看定义）"]
        else:
            payload["key"] = lines
        payload["evidence"] = list(payload.get("evidence") or [])[:4]
    else:
        conclusion = str(payload.get("conclusion") or "").strip()
        payload["conclusion"] = f"{head}｜{conclusion}" if conclusion else head
        payload["key"] = list(payload.get("key") or [])

    data["bank"] = {
        "tool": name,
        "kind": kind,
        "args_used": sorted(used) if kind == "recipe" else sorted(args),
    }
    payload["data"] = data
    if not payload.get("next"):
        fresh_item = get_tool(name) or {}
        stats = fresh_item.get("stats") if isinstance(fresh_item.get("stats"), Mapping) else {}
        if str(fresh_item.get("status")) == "draft" and _as_int(
            stats.get("ok"), 0, maximum=10**9
        ) >= 2:
            payload["next"] = (
                f"这个工具已经成功 {stats.get('ok')} 次：dah action=bank sub=promote name={name}"
            )
    return payload


def _sub_note(params: Mapping[str, Any]) -> dict[str, Any]:
    path = str(params.get("path") or params.get("script") or "").strip()
    if not path:
        return R.fail("note 需要 path（要记录的脚本路径）",
                      next_='如 {"sub":"note","path":"scripts/fix_csv.py","task":"修 CSV 列不对齐"}')
    entry = note_candidate(path, str(params.get("task") or ""), ok=bool(params.get("ok", True)))
    if not entry:
        return R.fail(f"没记下来：{path} 不是可读文件（或内容为空）",
                      next_="确认路径存在且有内容；本命令只是记录候选，不会复制脚本")
    total = len([row for row in candidates(limit=1000)])
    return R.ok(
        f"已记录候选（sha {entry['sha']}）——这个脚本现在还不算工具",
        key=[f"路径：{entry['path']}（{R.size(entry['bytes'])}）",
             f"候选池共 {total} 组（同内容重复越多越该沉淀）"],
        next_="dah action=bank sub=candidates 看候选 → sub=save 把它沉淀成工具",
        data={"sha": entry["sha"], "path": entry["path"]},
    )


def _sub_candidates(params: Mapping[str, Any]) -> dict[str, Any]:
    limit = _as_int(params.get("limit"), 10)
    rows = candidates(limit=limit)
    if not rows:
        return R.ok(
            "候选池是空的（还没记录过自造脚本）",
            key=["模型写了可复用脚本后，用 dah action=bank sub=note path=<脚本> 记一笔",
                 "或者直接 save：dah action=bank sub=save name=<名> steps=[…]"],
            data={"count": 0},
        )
    keys = [
        f"{row['count']} 次 · {R.clip(row['path'], 70)} · {R.size(row['bytes'])}"
        + (f" · {row['task']}" if row["task"] else "")
        for row in rows
    ]
    top = rows[0]
    return R.ok(
        f"候选 {len(rows)} 组；最该沉淀的是重复 {top['count']} 次的那个",
        key=keys,
        next_=f"沉淀：dah action=bank sub=save name=<名> steps=[…]（脚本类用 kind=script, script={top['path']}）",
        data={"count": len(rows), "top": top["path"]},
    )


def _sub_promote(params: Mapping[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "").strip()
    if not name:
        return _missing_name("要晋升哪个工具")
    item = get_tool(name)
    if item is None:
        return R.fail(f"没有这个工具：{name}",
                      next_="dah action=bank sub=list 看清单")
    stats = item.get("stats") if isinstance(item.get("stats"), Mapping) else {}
    uses = _as_int(stats.get("uses"), 0, maximum=10**9)
    wins = _as_int(stats.get("ok"), 0, maximum=10**9)
    if wins == 0 and not params.get("force"):
        return R.fail(
            f"工具 {name} 还没成功跑过（用 {uses} 次 / 成功 {wins} 次），不能升 stable",
            next_="先用 sub=run 真跑通至少一次；确定要强制升级就传 force=true",
        )
    item["status"] = "stable"
    item["promoted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _save_tool(item)
    return R.ok(
        f"工具 {name} 已升为 stable（成功 {wins}/{uses} 次）",
        key=["从现在起它会参与自动匹配：给 task 就能找到它",
             f"提示：dah action=bank sub=run task=\"<同类任务描述>\""],
        data={"name": name, "status": "stable"},
    )


def _sub_remove(params: Mapping[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "").strip()
    if not name:
        return _missing_name("要删哪个工具")
    item = get_tool(name)
    if item is None:
        return R.fail(f"没有这个工具：{name}",
                      next_="dah action=bank sub=list 看清单")
    if not params.get("confirm"):
        return R.fail(
            f"要删 {name} 需要 confirm=true（当前只预演）",
            key=[f"会删除：{bank_dir() / (name + '.json')}"],
            next_=f'dah action=bank sub=remove name={name} confirm=true',
        )
    source = bank_dir() / f"{name}.json"
    trash = Path(paths.DATA_DIR) / "trash"
    trash.mkdir(parents=True, exist_ok=True)
    target = trash / f"{time.strftime('%Y%m%d-%H%M%S')}-bank-{name}.json"
    try:
        source.rename(target)
    except OSError as exc:
        return R.fail(f"删除失败：{exc}", next_="检查文件是否被占用；或手动删除")
    _CACHE["stamp"] = None
    return R.ok(f"已删除工具 {name}（进回收站，可恢复）",
                key=[f"回收站：{R.rel(target)}"],
                data={"name": name, "trash": str(target)})


def _sub_stats(params: Mapping[str, Any]) -> dict[str, Any]:
    found = tools()
    if not found:
        return R.ok("工具银行是空的", data={"count": 0})
    by_status: dict[str, int] = {}
    total_uses = 0
    total_ok = 0
    top: list[tuple[int, str]] = []
    for name, item in found.items():
        status = str(item.get("status") or "draft")
        by_status[status] = by_status.get(status, 0) + 1
        stats = item.get("stats") if isinstance(item.get("stats"), Mapping) else {}
        uses = _as_int(stats.get("uses"), 0, maximum=10**9)
        wins = _as_int(stats.get("ok"), 0, maximum=10**9)
        total_uses += uses
        total_ok += wins
        if uses:
            top.append((uses, name))
    top.sort(reverse=True)
    rate = f"{total_ok / total_uses * 100:.0f}%" if total_uses else "—"
    lines = [
        f"共 {len(found)} 个工具：" + "、".join(f"{k} {v}" for k, v in sorted(by_status.items())),
        f"累计调用 {total_uses} 次，成功 {total_ok} 次（{rate}）",
        f"候选池：{len(candidates(limit=1000))} 组",
    ]
    if top:
        lines.append("最常用：" + "、".join(f"{name}({uses})" for uses, name in top[:5]))
    return R.ok(
        f"工具银行 {len(found)} 个工具、累计 {total_uses} 次调用",
        key=lines,
        data={"count": len(found), "by_status": by_status, "uses": total_uses, "ok": total_ok},
    )


# ---------------------------------------------------------------------------
# 「边学边做」提醒钩子（在 dispatch 里调用，只加一行，不改变行为）
# ---------------------------------------------------------------------------
#: `code` 里会产生新脚本的子命令
_CODE_WRITE_SUBS = ("write", "patch")


def _is_bank_script(path: str) -> bool:
    """这个脚本是否已经是一条 script 类工具（已沉淀就别再提醒）。"""
    try:
        wanted = str(Path(path).resolve()).lower()
    except OSError:
        wanted = str(path).lower()
    for item in tools().values():
        script = str(item.get("script") or "")
        if not script:
            continue
        try:
            candidate = str(Path(script).resolve()).lower()
        except OSError:
            candidate = script.lower()
        if candidate == wanted:
            return True
    return False


def hint_lines(
    task: str,
    action: str,
    params: Mapping[str, Any],
    payload: Mapping[str, Any],
) -> list[str]:
    """返回最多 2 行提示：① 有匹配的已沉淀工具；② 刚写的脚本值得沉淀。

    设计原则：**只提醒、不自动沉淀**。自动攒工具会攒出一堆没人验证过的半成品，
    下次还得逐个排查；提醒一行（≈30 token）让模型自己决定，成本最低、可控性最好。
    任何异常都静默——提示层永远不能影响主流程。
    """
    if action == "bank":
        return []
    lines: list[str] = []
    try:
        ranked = match(task)
        if ranked:
            name, hits = ranked[0]
            lines.append(
                f"相关自造工具：{name}（命中 {hits} 词，dah action=bank sub=run name={name}）"
            )
    except Exception:  # noqa: BLE001 - 提示失败不影响主流程
        pass
    try:
        if action == "code" and payload.get("ok"):
            sub = str(params.get("sub") or "").strip().lower()
            raw_path = params.get("path")
            path = (raw_path if isinstance(raw_path, str) else "").strip()
            if sub in _CODE_WRITE_SUBS and path.lower().endswith(".py") and not _is_bank_script(path):
                lines.append(f"可沉淀成工具：dah action=bank sub=note path={path}")
    except Exception:  # noqa: BLE001
        pass
    return lines[:2]


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
_SUBS: dict[str, Any] = {
    "list": _sub_list,
    "show": _sub_show,
    "save": _sub_save,
    "note": _sub_note,
    "candidates": _sub_candidates,
    "promote": _sub_promote,
    "remove": _sub_remove,
    "stats": _sub_stats,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """家族入口：按 sub 分派（注册表已保证 sub 合法，这里只兜意外）。"""
    name = str(sub or "list").strip().lower()
    if name == "run":
        return _sub_run(params or {}, task, budget)
    handler = _SUBS.get(name)
    if handler is None:
        return R.fail(
            f"不认识的 bank 子命令：{name}",
            key=[f"可选：{'、'.join(list(_SUBS) + ['run'])}"],
            next_="dah_help query=bank 看全部子命令与参数",
        )
    try:
        return handler(params or {})
    except Exception as exc:  # noqa: BLE001 - 家族内部异常要变成可读失败
        return R.fail(
            f"bank.{name} 内部异常：{type(exc).__name__}: {exc}",
            next_="检查参数类型；持续失败用 action=diagnose 贴报错",
        )


__all__ = [
    "KINDS", "MAX_STEPS", "NAME_RE", "SPEC", "STATUSES", "bank_dir", "candidates",
    "get_tool", "hint_lines", "match", "note_candidate", "prepare_steps", "run",
    "tools", "validate_recipe",
]
