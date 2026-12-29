"""bigproject 大项目能力的 MCP 工具适配层（5 个工具）。

把 `dah.bigproject` 的确定性大项目能力暴露给 DSH（工具前缀 `mcp__dah__bigproject_*`）：

    bigproject_state(workspace)                      → ProjectStateStore.describe()（只读，首次可能建空状态文件）
    bigproject_resume(workspace)                     → ProjectStateStore.resume_plan()（只读：从哪层续跑/下一步）
    bigproject_impact(workspace, changed)            → impact().to_dict()（只读：AST 影响面：文件/符号/测试/建议任务）
    bigproject_scale(spec_path="", modules=8, kind)  → 规模规划：SPEC 或合成 spec → 任务/分层/里程碑/工作量估算/问题
    bigproject_rename(workspace, old, new, apply=False) → 确定性重命名（默认 dry-run 预览，apply=true 才落盘）

约定：
- 每个函数返回 MCP 工具可直接使用的 dict（含中文 `summary` + 结构化字段）；
- 失败一律返回 `{"is_error": True, "error": ..., "hint": ...}`（server 不会把异常抛给客户端）；
- 只读工具显式标 `read_only=True`；rename 是唯一会改文件的工具（`apply=true` 时）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

#: 合成项目模块数上限（防止一次规划过重）
_MAX_MODULES = 50
#: 默认合成项目类型
_DEFAULT_KIND = "crud-cli"

#: 各工具失败时的下一步提示
_HINTS: dict[str, str] = {
    "state": "确认 --workspace 指向真实项目目录；项目状态在 <workspace>/.dah/state.json（先跑 dah project init/run 才会产生）",
    "resume": "确认 --workspace 指向真实项目目录；没有状态时先跑 dah project init/contract/plan",
    "impact": "changed 用相对 workspace 的文件路径（如 src/store.py）；文件必须在工作区内且是 Python 源文件",
    "scale": "spec_path 指向存在的 SPEC.md（含「## 文件」清单），或改用 modules+kind 走合成规模规划",
    "rename": "确认 old 符号名存在于该工作区；先用 bigproject_impact 或 grep 定位符号所属文件",
}


def _fail(tool: str, message: str, *, hint: str = "", **extra: Any) -> dict[str, Any]:
    """统一失败结果：is_error + 明确原因 + 下一步提示。"""
    hint_key = tool.replace("bigproject_", "")
    payload: dict[str, Any] = {
        "summary": f"{tool} 失败：{message}",
        "is_error": True,
        "error": message,
        "hint": hint or _HINTS.get(hint_key, ""),
    }
    payload.update(extra)
    return payload


def _workspace(workspace: str) -> Path:
    """校验并解析工作区（必须是已存在的目录，避免误建目录）。"""
    raw = str(workspace or "").strip()
    if not raw:
        raise ValueError("workspace 不能为空")
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise ValueError(f"工作区不存在或不是目录: {path}")
    return path.resolve()


def _changed_list(changed: Any) -> list[str]:
    """changed 归一化：字符串（逗号分隔）或数组 → 去空去重保序。"""
    if isinstance(changed, str):
        items = [item.strip() for item in changed.replace("，", ",").split(",")]
    elif isinstance(changed, (list, tuple)):
        items = [str(item).strip() for item in changed]
    elif changed is None:
        items = []
    else:
        items = [str(changed).strip()]
    result: list[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    if not result:
        raise ValueError("changed 不能为空（文件名/相对路径，字符串或数组）")
    return result


# ---------------------------------------------------------------------------
# 1) 状态
# ---------------------------------------------------------------------------
def bigproject_state(workspace: str) -> dict[str, Any]:
    """大项目状态快照（阶段/状态/里程碑统计/漂移/下一步）。

    只读查询；若 `<workspace>/.dah/state.json` 不存在会初始化一个空状态文件
    （ProjectStateStore.load 的语义），因此首次调用后工作区会多出 `.dah/`。
    """
    try:
        path = _workspace(workspace)
        from ..bigproject.state import ProjectStateStore

        store = ProjectStateStore(path)
        existed = store.state_path.is_file()
        data = store.describe()
        milestones = data.get("milestones") or {}
        summary = (
            f"大项目状态 {data.get('project_key')}：{data.get('phase')}/{data.get('status')}；"
            f"里程碑 {milestones.get('passed', 0)}/{milestones.get('total', 0)} 通过"
            f"（失败 {milestones.get('failed', 0)}）；下一步：{data.get('next_action')}"
        )
        return {
            "summary": summary,
            "read_only": True,
            "workspace": str(path),
            "state_existed": existed,
            "state_file": str(store.state_path),
            "state": data,
        }
    except Exception as exc:  # noqa: BLE001 - 工具失败必须返回 isError，不抛给客户端
        return _fail("bigproject_state", f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 2) 断点续跑
# ---------------------------------------------------------------------------
def bigproject_resume(workspace: str) -> dict[str, Any]:
    """断点续跑计划（resume_from / 已完成 / 失败 / 待跑里程碑 / 下一步动作）。"""
    try:
        path = _workspace(workspace)
        from ..bigproject.state import ProjectStateStore

        store = ProjectStateStore(path)
        data = store.resume_plan()
        completed = data.get("completed_milestones") or []
        failed = data.get("failed_milestones") or []
        pending = data.get("pending_milestones") or []
        summary = (
            f"续跑计划 {data.get('project_key')}：阶段 {data.get('phase')}/{data.get('status')}；"
            f"resume_from=L{data.get('resume_from', 0)}；已完成 {len(completed)}、失败 {len(failed)}、"
            f"待跑 {len(pending)}；下一步：{data.get('next_action')}"
        )
        return {"summary": summary, "read_only": True, "workspace": str(path), "resume": data}
    except Exception as exc:  # noqa: BLE001
        return _fail("bigproject_resume", f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 3) 影响面
# ---------------------------------------------------------------------------
def bigproject_impact(workspace: str, changed: Any) -> dict[str, Any]:
    """AST 影响面：改这些文件会波及哪些文件/符号/测试/入口，并给建议验证任务（只读）。"""
    try:
        path = _workspace(workspace)
        changed_list = _changed_list(changed)
        from ..bigproject.impact import impact

        report = impact(path, changed_list)
        data = report.to_dict() if hasattr(report, "to_dict") else dict(report)
        affected_files = data.get("affected_files") or []
        affected_symbols = data.get("affected_symbols") or []
        affected_tests = data.get("affected_tests") or []
        summary = (
            f"影响面：改动 {len(changed_list)} 个文件 → 受影响文件 {len(affected_files)}、"
            f"符号 {len(affected_symbols)}、测试 {len(affected_tests)}；"
            f"入口可达={data.get('entry_reachable')}，循环={len(data.get('cycles') or [])}"
        )
        return {
            "summary": summary,
            "read_only": True,
            "workspace": str(path),
            "changed": changed_list,
            "impact": data,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail("bigproject_impact", f"{type(exc).__name__}: {exc}", changed=changed)


# ---------------------------------------------------------------------------
# 4) 规模规划
# ---------------------------------------------------------------------------
def bigproject_scale(
    spec_path: str = "", modules: int = 8, kind: str = _DEFAULT_KIND
) -> dict[str, Any]:
    """大项目规模规划（不落盘项目文件）：

    - 给 spec_path：读 SPEC.md → plan_project → 任务/分层/里程碑/估算/问题/模块图；
    - 否则：`synthetic_spec(modules, kind)` 合成 spec 走同一链路（快速规划、确定性）。
    """
    try:
        from ..bigproject.scale import (
            estimate_project,
            module_graph,
            plan_milestones,
            validate_scale,
        )
        from ..bigproject.stress import SYNTH_KINDS, synthetic_spec
        from ..patterns import parse_blueprint
        from ..planner import plan_project
        from ..spec import from_markdown

        raw_spec_path = str(spec_path or "").strip()
        source = "spec" if raw_spec_path else "synthetic"
        resolved_modules = 0
        resolved_kind = ""
        if source == "spec":
            path = Path(raw_spec_path).expanduser()
            if not path.is_file():
                raise FileNotFoundError(f"SPEC 文件不存在: {path}")
            markdown = path.read_text(encoding="utf-8")
            spec_label = str(path)
        else:
            resolved_kind = str(kind or _DEFAULT_KIND).strip().lower()
            if resolved_kind not in SYNTH_KINDS:
                raise ValueError(f"kind 非法: {kind!r}（可选: {', '.join(SYNTH_KINDS)}）")
            try:
                resolved_modules = int(modules)
            except (TypeError, ValueError):
                resolved_modules = 8
            resolved_modules = max(1, min(_MAX_MODULES, resolved_modules))
            markdown = synthetic_spec(resolved_modules, resolved_kind).spec_markdown
            spec_label = f"synthetic_{resolved_kind}_{resolved_modules}"

        spec = from_markdown(markdown)
        blueprint = parse_blueprint(markdown)
        plan = plan_project(spec, blueprint=blueprint)
        milestones = plan_milestones(plan)
        estimate = estimate_project(plan)
        problems = validate_scale(plan)
        graph = module_graph(blueprint)
        scale = {
            "source": source,
            "spec_label": spec_label,
            "plan_id": plan.plan_id,
            "mode": plan.mode,
            "tasks": len(plan.tasks),
            "layers": len(plan.layers),
            "layer_sizes": [len(layer) for layer in plan.layers],
            "milestones": milestones,
            "estimate": estimate,
            "problems": problems,
            "module_graph": graph,
        }
        summary = (
            f"规模规划（{source}：{spec_label}）：{len(plan.tasks)} 任务 / {len(plan.layers)} 层 / "
            f"{len(milestones)} 里程碑；预估 {estimate.get('loc', {}).get('expected', '?')} 行、"
            f"{estimate.get('estimated_minutes', {}).get('expected', '?')} 分钟；问题 {len(problems)} 条"
        )
        return {
            "summary": summary,
            "read_only": True,
            "source": source,
            "spec_path": raw_spec_path,
            "modules": resolved_modules,
            "kind": resolved_kind,
            "scale": scale,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(
            "bigproject_scale",
            f"{type(exc).__name__}: {exc}",
            spec_path=spec_path,
            modules=modules,
            kind=kind,
        )


# ---------------------------------------------------------------------------
# 5) 确定性重命名
# ---------------------------------------------------------------------------
def bigproject_rename(
    workspace: str, old: str, new: str, apply: bool = False
) -> dict[str, Any]:
    """确定性符号重命名（AST 级，默认 dry-run；apply=true 才真正改文件）。

    会改文件的工具：仅在 apply=true 时落盘（写前有 .dah/refactor journal，可追溯）。
    """
    try:
        path = _workspace(workspace)
        old_name = str(old or "").strip()
        new_name = str(new or "").strip()
        if not old_name or not new_name:
            raise ValueError("old/new 不能为空")
        if old_name == new_name:
            raise ValueError("old 与 new 相同，无需重命名")
        from ..bigproject.refactor import rename_symbol

        result = rename_symbol(path, old_name, new_name, dry_run=not bool(apply))
        data = result if isinstance(result, dict) else {"result": result}
        changed_files = data.get("changed_files") or []
        ok = bool(data.get("ok"))
        mode_label = "dry-run 预览（未改文件）" if not apply else "已落盘"
        summary = (
            f"重命名 {old_name} → {new_name}（{mode_label}）：{len(changed_files)} 个文件 / "
            f"{data.get('total_edits', 0)} 处；ok={ok}，compile_ok={data.get('compile_ok')}"
        )
        payload: dict[str, Any] = {
            "summary": summary,
            "read_only": not bool(apply),
            "changed_files": [str(item.get("path")) for item in changed_files if isinstance(item, dict)],
            "workspace": str(path),
            "old": old_name,
            "new": new_name,
            "apply": bool(apply),
            "rename": data,
        }
        if not ok:
            # 精确原因必须往上带：`rename_symbol` 的 error 会说明是"符号不存在"、
            # "歧义拒做（疑似 re-export：main.py -> pkg）"还是"没有可改写的引用"。
            # 原来一律泛化成「可能不存在或存在歧义」，把安全策略的说明丢了（第 52 轮实测）。
            precise = str(data.get("error") or "").strip()
            payload.update(
                {
                    "is_error": True,
                    "error": (
                        f"重命名未完成：{precise}" if precise
                        else f"重命名未完成：old={old_name} 可能不存在或存在歧义"
                    ),
                    "error_precise": precise,
                    "hint": _HINTS["rename"],
                }
            )
        return payload
    except Exception as exc:  # noqa: BLE001
        return _fail(
            "bigproject_rename",
            f"{type(exc).__name__}: {exc}",
            workspace=workspace,
            old=old,
            new=new,
        )


__all__ = [
    "bigproject_impact",
    "bigproject_rename",
    "bigproject_resume",
    "bigproject_scale",
    "bigproject_state",
]
