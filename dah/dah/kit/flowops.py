"""dah/kit/flowops.py — 编排家族：把多步确定性操作压成一次调用（省 token 的大杀器）。

为什么需要：模型每调一次工具就多一次往返（+几百 token 上下文）。"写文件→跑测试→读结果"
这种固定流水线，如果一次调用就能跑完，往返成本从 N 次降到 1 次，而且中间结果不用进上下文。

安全边界：steps ≤12；禁止递归调用 flow；每步 budget 按步数均分；任一步失败默认停止
（`continue_on_error=true` 可继续）；步骤里只能调 DAH 自己的 action（经 toolgroup 注入的
执行内核），不碰 shell。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from . import result as R
from . import track
from .spec import Spec, Sub

#: 单次编排最多步数
MAX_STEPS = 12

#: batch 单次最多条目
MAX_BATCH = 20

#: 变量替换最大深度（防循环引用炸栈）
MAX_DEPTH = 3

#: 变量占位符：${a.b.c} 或 $a
#: 头名允许**数字开头**：`out` 缺省时按步骤序号导出（`${1.data.value}`），
#: 而 [A-Za-z_] 开头的正则会把 `${1.…}` 整串漏掉 → 变量永远"没有来源"、按字面量使用
#: （第 54 轮实测：calc 算出 42，下一步收到的却是字符串 "${1.data.value}"）。
VAR_PATTERN = re.compile(r"\$\{([\w\-][\w.\-]*)\}|\$([A-Za-z_][\w.\-]*)")
#: 「整串就是一个占位符」的判定（用于保留原类型）。必须全匹配，否则带前后缀的串
#: （`${x.data.value}/2`）会被误当成整串变量，产生**假 missing 警告**。
_WHOLE_VAR_RE = re.compile(r"^\$\{([\w\-][\w.\-]*)\}$|^\$([A-Za-z_][\w.\-]*)$")

SPEC = Spec(
    name="flow",
    subs=(
        Sub("plan", "预演步骤（只校验结构，不执行）", "steps"),
        Sub("run", "顺序执行 steps（变量传递/失败即停）", "steps?, continue_on_error?"),
        Sub("batch", "同一 action 对多项输入批量执行", "action, items?, sub?"),
    ),
    when="确定性多步编排（一次调用跑完一条流水线）",
    args="sub?, steps?, action?, items?, continue_on_error?",
    example='{"action":"flow","params":{"sub":"run","steps":[{"action":"sys","sub":"info","out":"i"},{"action":"text","sub":"stats","text":"${i.conclusion}"}]}}',
    keywords={
        "流水线": 3, "编排": 3, "批量执行": 3, "多步": 3, "依次执行": 3,
        "串起来": 3, "管道": 3, "组合调用": 3, "工作流": 3, "分步": 3, "一条龙": 2,
    },
    module=__name__,
    cost="slow",
    safety=(),
    notes=(
        "steps ≤12；禁止递归 flow；每步 budget 均分。"
        "变量写法 ${out名.字段}——导出的是整块 payload，所以写 ${i.data.value} 或 ${i.conclusion}，"
        "没有 .out 这一层（写成 ${i.out.data.value} 会取不到字段、按字面量算，虽会警告但白跑一次）；"
        "默认子命令是 plan（只预演），要真跑必须显式 sub=run"
    ),
)


# ---------------------------------------------------------------------------
# 步骤解析
# ---------------------------------------------------------------------------
def _steps(params: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """规范化 steps：返回 (步骤列表, 错误)。"""
    raw = params.get("steps")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            return [], f"steps 不是合法 JSON：{exc}"
    if raw is None and params.get("data") is not None:
        raw = params.get("data")
    if not isinstance(raw, list) or not raw:
        return [], "需要 steps（非空数组）"
    if len(raw) > MAX_STEPS:
        return [], f"steps 过多（{len(raw)} > {MAX_STEPS}），拆成多次调用"
    steps: list[dict[str, Any]] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            return [], f"第 {index} 步不是对象"
        action = str(item.get("action") or "").strip().lower()
        if not action:
            return [], f"第 {index} 步缺 action"
        if action == "flow":
            return [], f"第 {index} 步是 flow 自己（禁止递归编排）"
        step: dict[str, Any] = {
            "action": action,
            "sub": str(item.get("sub") or "").strip().lower(),
            "params": item.get("params") if isinstance(item.get("params"), dict) else {},
            # `out` 缺省时用**步骤序号**：注释与示例都写 `${1.data.value}`（按序号引用上一步），
            # 但实现原来只在显式给 out 时才导出，于是 `${1.…}` 永远"没有来源"、被按字面量使用
            # —— 流水线的变量传递等于废掉（第 54 轮实测：calc 算出 42，下一步却把
            # "${1.data.value}" 这个字符串拿去统计）。
            "out": str(item.get("out") or "").strip() or str(index),
            "optional": bool(item.get("optional")),
        }
        if isinstance(item.get("params"), dict) is False:
            # 允许把参数直接写在 step 顶层（更省 token）
            extra = {key: value for key, value in item.items()
                     if key not in {"action", "sub", "params", "out", "optional"}}
            if extra:
                step["params"] = {**step["params"], **extra}
        steps.append(step)
    return steps, ""


def _describe(step: dict[str, Any]) -> str:
    """一行描述一个步骤（plan / run 结果共用）。"""
    sub = f"({step['sub']})" if step["sub"] else ""
    keys = "、".join(list(step["params"])[:6]) or "无参"
    flags = "".join([" opt" if step["optional"] else "", f" →${step['out']}" if step["out"] else ""])
    return f"{step['action']}{sub}：{keys}{flags}"


def _lookup(scope: dict[str, Any], name: str) -> tuple[bool, Any]:
    """变量取值：支持 a.b.c 与 a.0。"""
    if name in scope:
        return True, scope[name]
    head, _, tail = name.partition(".")
    if head not in scope:
        return False, None
    current: Any = scope[head]
    if not tail:
        return True, current
    for part in tail.split("."):
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, current


def _head_exported(scope: dict[str, Any], name: str) -> bool:
    """占位符的**头名**在作用域里吗？用来区分「变量名从未导出」与「导出了但取不到该字段」。"""
    return name.partition(".")[0] in scope


def _local_template_names(params: dict[str, Any]) -> set[str]:
    """本步 params 里**由下游 action 自己提供**的模板变量名。

    例如 `text.template` 的 `${name}` 来自同一步的 `params.vars = {"name": "world"}`，
    那不是跨步引用，不该被当成"没有来源"报警（第 65 轮：假警告导致正文写"结果不可信"，
    模型以为失败而重跑，白烧一轮往返）。

    只认**同一份 params 里**的键名集合（`vars`/`labels`/`columns` 等 dict 的 keys），
    绝不看别处 —— 这样 `${s.conclusion}` 里写错的 `s` 依然会被正确报警。
    """
    names: set[str] = set()
    for key in ("vars", "labels", "columns", "fields", "mapping"):
        value = params.get(key)
        if isinstance(value, dict):
            names.update(str(name) for name in value)
        elif isinstance(value, (list, tuple)):
            names.update(str(item) for item in value)
    return names


def _substitute(value: Any, scope: dict[str, Any], depth: int = 0,
                missing: list[tuple[str, bool]] | None = None,
                *, local_names: set[str] | None = None) -> Any:
    """递归替换 `$var` / `${var.field}`（只替换字符串；深度受限）。

    整串就是一个变量时**保留原类型**（对象/数组直接传下去），这样 `${a.data.rows}` 能把
    上一步的结构化结果直接喂给下一步，而不是变成一段 JSON 文本。

    `missing` 收集**没解析上的占位符** `[(全名, 头部是否在作用域)]`：未解析时占位符原样保留
    （便于排查），但调用方必须把这件事**说出来**——否则模型会拿到一个基于字面量算出来的、
    看着完全正常的错结果（真实踩坑：`${s.conclusion}` 里 `s` 没导出，第二步算了字面量的字符数）。

    `local_names`：由**下游 action 自己**提供的模板变量名（见 `_local_template_names`）。
    这些名字命中时原样保留、**不记 missing**——既不是跨步引用，也不是写错。
    """
    if depth > MAX_DEPTH:
        return value
    if isinstance(value, str):
        stripped = value.strip()
        # 「整串就是一个变量」必须**用正则全匹配**，不能只看"以 $ 开头且无空格"：
        # `"${base.data.value}/2"` 以前会进入这里、被取成 name="{base.data.value}/2"，
        # `_lookup` 取不到 → 记一条假 missing（"没有来源"），紧接着第 170 行才正常替换成
        # "100/2"。结果是**值传对了、警告却是假的**（第 54 轮实测）。
        whole = _WHOLE_VAR_RE.match(stripped)
        if whole is not None:
            name = whole.group(1) or whole.group(2) or ""
            if name:
                found, resolved = _lookup(scope, name)
                if found:
                    return resolved
                if local_names and name.partition(".")[0] in local_names:
                    return value
                if missing is not None:
                    missing.append((name, _head_exported(scope, name)))
        return VAR_PATTERN.sub(
            lambda match: _replace_var(match, scope, missing, local_names=local_names), value
        )
    if isinstance(value, dict):
        return {key: _substitute(item, scope, depth + 1, missing, local_names=local_names)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, scope, depth + 1, missing) for item in value]
    return value


def _head_exported(scope: dict[str, Any], name: str) -> bool:
    """占位符的**头名**在作用域里吗？用来区分「变量名从未导出」与「导出了但取不到该字段」。"""
    return name.partition(".")[0] in scope


def _replace_var(match: re.Match[str], scope: dict[str, Any], missing: list[tuple[str, bool]] | None = None,
                 *, local_names: set[str] | None = None) -> str:
    """替换单个占位符；变量不存在就原样保留，并记进 `missing` 让调用方报出来。

    `local_names` 里的名字是**下游 action 自己的模板变量**（如 `text.template` 的 `vars`），
    原样保留且不记 missing —— 它们既不是跨步引用，也不是写错。
    """
    name = match.group(1) or match.group(2) or ""
    if local_names and name.partition(".")[0] in local_names:
        return match.group(0)
    found, resolved = _lookup(scope, name)
    if not found:
        if missing is not None:
            missing.append((name, _head_exported(scope, name)))
        return match.group(0)
    return R.clip(_text_of(resolved), 2000)


def _available_keys(scope: dict[str, Any], name: str, limit: int = 6) -> str:
    """`name` 那个变量在作用域里**实际能取到的一级键**（给自纠用）。

    这行是为了省一次往返：模型写 `${s1.out.data.value}` 时其实该写 `${s1.data.value}`
    （导出的是整块 payload，不是 `out` 包一层）。只说「取不到该字段」它还得再猜一次；
    把真实键列出来，一次就能改对。
    """
    head = str(name or "").split(".", 1)[0]
    value = scope.get(head)
    if isinstance(value, dict):
        keys = [str(key) for key in value]
    elif isinstance(value, list):
        return f"{head} 是列表（{len(value)} 项），取元素用 {head}[0]"
    else:
        return f"{head} 是{type(value).__name__}，不能再往下取字段"
    if not keys:
        return f"{head} 是空对象"
    shown = "、".join(keys[:limit])
    if len(keys) > limit:
        shown += f"…（共 {len(keys)} 个）"
    return f"{head} 的可用键：{shown}"


def _missing_lines(index: int, found: list[tuple[str, bool]], scope: dict[str, Any]) -> list[str]:
    """把未解析的占位符整理成给人看的提示行（带**可用的键**，便于一次改对）。"""
    if not found:
        return []
    exported = "、".join(sorted(scope)) or "（无）"
    never = sorted({name for name, head_ok in found if not head_ok})
    bad_path = sorted({name for name, head_ok in found if head_ok})
    lines: list[str] = []
    if never:
        lines.append(
            f"第 {index} 步的 {'、'.join('${' + n + '}' for n in never)} 没有来源"
            f"（这一步之前导出的变量：{exported}）→ 已按字面量使用，结果不可信"
        )
    if bad_path:
        hints = sorted({_available_keys(scope, name) for name in bad_path})
        lines.append(
            f"第 {index} 步的 {'、'.join('${' + n + '}' for n in bad_path)} 取不到该字段"
            "（变量导出了但没有这个路径）→ 已按字面量使用，结果不可信"
        )
        lines.append("正确写法：" + "；".join(hints))
    return lines



def _text_of(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return ""
    return str(value)


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def _placeholder_names(value: Any, depth: int = 0) -> list[str]:
    """列出参数里出现的所有占位符名（静态扫描，不求值）。"""
    if depth > MAX_DEPTH:
        return []
    names: list[str] = []
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("$") and " " not in stripped and not stripped.endswith("}"):
            names.append(stripped[1:])
        names.extend(match.group(1) or match.group(2) or "" for match in VAR_PATTERN.finditer(value))
    elif isinstance(value, dict):
        for item in value.values():
            names.extend(_placeholder_names(item, depth + 1))
    elif isinstance(value, list):
        for item in value:
            names.extend(_placeholder_names(item, depth + 1))
    return [name for name in names if name]


def _plan_warnings(steps: list[dict[str, Any]]) -> list[str]:
    """零成本预演：只靠「前面的 out」静态判断变量名能不能接上（路径对不对得跑才知道）。"""
    exported: list[str] = []
    warns: list[str] = []
    for index, step in enumerate(steps, 1):
        heads: list[str] = []
        for name in _placeholder_names(step["params"]):
            head = name.partition(".")[0]
            if head not in exported and head not in heads:
                heads.append(head)
        if heads:
            available = "、".join(exported) or "（无）"
            warns.append(
                f"第 {index} 步用到的 {'、'.join('${' + h + '}' for h in heads)} 在前面没有 out 导出它"
                f"（此前导出：{available}）→ run 时会被当字面量，结果不可信"
            )
        if step["out"]:
            exported.append(step["out"])
    return warns


def _plan(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    steps, why = _steps(params)
    if why:
        return R.fail(why, next_='如 {"sub":"plan","steps":[{"action":"file","sub":"list","params":{"path":"."}}]}')
    key = [f"{index}. {_describe(step)}" for index, step in enumerate(steps, 1)]
    warns = _plan_warnings(steps)
    try:
        from . import dispatcher as _dispatcher

        dispatch = _dispatcher()
    except Exception:  # noqa: BLE001 - 未初始化时只是提示，不影响 plan
        dispatch = None
    if dispatch is None:
        key.append("提示：当前未注入执行内核，run 不可用（通过 MCP 调用 dah 工具即可）")
    total = sum(len(step["params"]) for step in steps)
    if warns:
        # 预演的价值就在这一刻：零成本抓到接不上的变量（放到最前面，别被预算砍掉）
        key = ["⚠ " + item for item in warns] + key
        return R.fail(
            f"预演发现 {len(warns)} 处变量接不上（{len(steps)} 步，共 {total} 个参数）",
            key=key,
            next_=(
                "若是笔误：给上游步骤加 \"out\":\"名字\"，或把占位符改成真实导出的名字，再跑 plan 复核；"
                "若本来就要把 ${...} 原样传给下游（如 shell 变量）：忽略这条，直接 sub=run"
            ),
            data={"steps": steps, "count": len(steps), "warnings": warns},
        )
    return R.ok(f"将顺序执行 {len(steps)} 步（共 {total} 个参数，变量都能接上）", key=key,
                next_="确认后把 sub 换成 run 执行",
                data={"steps": steps, "count": len(steps), "warnings": []})


def _run(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    steps, why = _steps(params)
    if why:
        return R.fail(why, next_='如 {"sub":"run","steps":[{"action":"store","sub":"set","params":{"key":"k","value":1}}]}')
    try:
        from . import dispatcher as _dispatcher

        dispatch = _dispatcher()
    except Exception:  # noqa: BLE001 - kit 未初始化时如实失败
        dispatch = None
    if dispatch is None:
        return R.fail(
            "flow 需要 toolgroup 注入执行内核（当前为独立测试/未初始化状态）",
            next_="通过 MCP toolgroup 调用（dah 工具）即可自动注入；独立脚本里请直接调各 action",
        )
    continue_on_error = R.env_flag(params, "continue_on_error")
    scope: dict[str, Any] = {}
    rows: list[tuple[str, str, str]] = []
    summaries: list[dict[str, Any]] = []
    warnings: list[str] = []
    failed = 0
    stopped_at = 0
    per_step_budget = max(200, int(budget // max(1, len(steps))))
    started_all = time.perf_counter()
    for index, step in enumerate(steps, 1):
        missing: list[tuple[str, bool]] = []
        call_params = _substitute(dict(step["params"]), scope, missing=missing,
                                  local_names=_local_template_names(step["params"]))
        if not isinstance(call_params, dict):
            call_params = {}
        if step["sub"]:
            call_params.setdefault("sub", step["sub"])
        # 未解析的占位符必须报出来：占位符会原样留下，handler 会把它当普通文本算，
        # 产出一个"看着正常"的错结果（比报错更难发现）。
        warnings.extend(_missing_lines(index, missing, scope))
        # 每一步也用同一套「传了但没被读」追踪（否则 flow 会把这类静默失败放大到 12 步）
        tracked = track.TrackedParams(call_params)
        step_started = time.perf_counter()
        payload = dispatch(step["action"], "", tracked, per_step_budget)
        elapsed = round((time.perf_counter() - step_started) * 1000, 1)
        notice = track.notice(step["action"], tracked)
        if notice:
            warnings.append(f"第 {index} 步 {notice[len('提示：'):]}")
        if step["out"]:
            scope[step["out"]] = payload
        ok = bool(payload.get("ok"))
        state = "ok" if ok else ("fail(optional)" if step["optional"] else "fail")
        rows.append((f"{index}.{step['action']}", state, f"{elapsed:.0f}ms"))
        summaries.append(
            {
                "step": index,
                "action": step["action"],
                "sub": step["sub"],
                "ok": ok,
                "optional": step["optional"],
                "elapsed_ms": elapsed,
                "conclusion": R.clip(payload.get("conclusion"), 160),
                "next": R.clip(payload.get("next"), 160),
            }
        )
        if not ok:
            failed += 1
            if not step["optional"] and not continue_on_error:
                stopped_at = index
                break
    total_ms = round((time.perf_counter() - started_all) * 1000, 1)
    table = R.table(("步骤", "结果", "耗时"), rows, max_rows=MAX_STEPS, max_col=24)
    key = table[:1] + table[2:] if len(table) > 2 else table  # 去掉分隔线省 token
    if summaries:
        key.append("末步：" + (summaries[-1]["conclusion"] or "（无结论）"))
        last_next = summaries[-1].get("next")
        if last_next and not summaries[-1]["ok"]:
            key.append("末步下一步：" + last_next)
    # 警告放在最前面：预算是从尾部砍关键行的，警告被砍掉等于没警告（§20 的原则）
    if warnings:
        key = ["⚠ " + item for item in warnings] + key
    if stopped_at:
        conclusion = f"{len(steps)} 步中停在第 {stopped_at} 步（失败 {failed} 步，{total_ms / 1000:.2f}s）"
        return R.fail(conclusion, key=key, next_=summaries[-1].get("next") or "修好失败步骤后重跑",
                      data={"steps": summaries, "stopped_at": stopped_at, "failed": failed,
                            "elapsed_ms": total_ms, "warnings": warnings})
    conclusion = f"{len(steps)} 步全部完成（失败 {failed} 步，{total_ms / 1000:.2f}s）"
    if warnings:
        conclusion += f"；有 {len(warnings)} 条警告，结果可能不可信（见关键区）"
    next_ = ("修掉警告里点名的问题（变量名/参数名）后重跑，当前结果不可信" if warnings else "")
    payload_data = {"steps": summaries, "failed": failed, "elapsed_ms": total_ms,
                    "scope": list(scope), "warnings": warnings}
    # `continue_on_error=true` 只是"不中断执行"，**不等于成功**（第 54 轮实测：
    # 2 步全失败时仍报 ok=true、「2 步全部完成」，模型会当成拿到结果）。
    if failed:
        failed_steps = [item.get("action") for item in summaries if not item.get("ok")]
        return R.fail(
            conclusion + f"；失败步骤：{'、'.join(str(name) for name in failed_steps[:4])}",
            key=key,
            next_=(
                "看关键区里失败步骤的「末步下一步」，修参数后只重跑失败项"
                if not warnings else
                "先修掉警告里点名的变量名/参数名，再重跑"
            ),
            data=payload_data,
        )
    return R.ok(conclusion, key=key, next_=next_, data=payload_data)


def _batch(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    action = str(params.get("action") or "").strip().lower()
    if not action:
        return R.fail("batch 需要 action（要批量跑哪个 action）", next_='如 {"sub":"batch","action":"calc","items":["1+1","2*2"]}')
    if action == "flow":
        return R.fail("batch 不能跑 flow（禁止递归编排）", next_="把内层步骤展开成 items")
    items = params.get("items")
    if isinstance(items, str) and items.strip():
        try:
            items = json.loads(items)
        except ValueError as exc:
            return R.fail(f"items 不是合法 JSON：{exc}", next_="items 传数组")
    if not isinstance(items, list) or not items:
        return R.fail("batch 需要 items（非空数组）", next_='如 {"items":["1+1","2*2"]}')
    if len(items) > MAX_BATCH:
        items = items[:MAX_BATCH]
    try:
        from . import dispatcher as _dispatcher

        dispatch = _dispatcher()
    except Exception:  # noqa: BLE001
        dispatch = None
    if dispatch is None:
        return R.fail("batch 需要 toolgroup 注入执行内核（当前未初始化）", next_="通过 MCP 调用 dah 工具即可")
    sub = str(params.get("sub") or "").strip()
    per_item_budget = max(160, int(budget // max(1, len(items))))
    rows: list[tuple[str, str, str]] = []
    ok_count = 0
    details: list[dict[str, Any]] = []
    for index, item in enumerate(items, 1):
        if isinstance(item, dict):
            call_params = {str(key): value for key, value in item.items()}
        else:
            call_params = {"text": _text_of(item)}
        if sub:
            call_params.setdefault("sub", sub)
        payload = dispatch(action, "", call_params, per_item_budget)
        ok = bool(payload.get("ok"))
        ok_count += 1 if ok else 0
        label = R.clip(_text_of(item), 30)
        rows.append((f"{index}.{label}", "ok" if ok else "fail", R.clip(payload.get("conclusion"), 48)))
        details.append({"index": index, "ok": ok, "conclusion": R.clip(payload.get("conclusion"), 160)})
    table = R.table(("输入", "结果", "结论"), rows, max_rows=10, max_col=48)
    key = table[:1] + table[2:] if len(table) > 2 else table
    conclusion = f"{action} 批量 {len(items)} 项：成功 {ok_count} / 失败 {len(items) - ok_count}"
    if ok_count == len(items):
        return R.ok(conclusion, key=key, data={"items": details, "ok": ok_count})
    return R.fail(conclusion, key=key, next_="看失败项的结论，修参数后重跑失败项",
                  data={"items": details, "ok": ok_count})


_SUB = {"plan": _plan, "run": _run, "batch": _batch}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """flow 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(f"flow 不支持 {sub}", next_="可用 sub：plan run batch")
    return handler(task, params or {}, budget)
