"""项目门禁桥：直接用用户已有的 guard sidecar（确定性门禁）或用内置降级门禁。

OWNED BY Lead。

为什么复用：<slm2-root>\\sidecar\\guard_server 是用户已经验证过的确定性项目守卫
（契约冻结 / 任务 DAG / 里程碑门禁 / 一次性干净环境 / 失败归因 / 影响面分析，
50 个测试通过）。本系统把它当"验证后端"，自己只负责把任务做出来。

接口：
    class GuardBridge:
        available -> bool
        init(goal="", title="") -> dict
        contract(goal_text="", spec_path="", force=False) -> dict
        plan(tasks: list[dict]) -> dict
        gate(kind="milestone", milestone_seq=None, keep_env=False) -> dict
        state() -> dict
        resume() -> dict
        impact(files) -> dict
    summarize_gate(result) -> GateSummary
    contract_from_guard(result) -> dict

返回统一为 dict（guard 业务错误 ok=False + hint，不抛异常）。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import paths, util
from .contract import check_symbols, expected_files, expected_symbols
from .schemas import GateSummary


class GuardBridge:
    def __init__(
        self,
        workspace: str | Path,
        *,
        db_path: str | Path | None = None,
        goal: str = "",
        title: str = "",
        use_guard: bool = True,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.goal = goal
        self.title = title or self.workspace.name
        self.db_path = Path(db_path) if db_path else (paths.DATA_DIR / "guard" / "projects.db")
        self._service = None
        self._available = bool(use_guard) and paths.guard_available()
        self._project_id = ""

    # ------------------------------------------------------------------
    # guard 后端
    # ------------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._available

    def _svc(self):
        if self._service is None:
            sidecar = str(paths.GUARD_SIDECAR)
            if sidecar not in sys.path:
                sys.path.insert(0, sidecar)
            from guard_server.service import GuardService  # type: ignore

            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._service = GuardService(db_path=self.db_path)
        return self._service

    def _call(self, name: str, fn) -> dict[str, Any]:
        try:
            payload = fn()
            if isinstance(payload, dict):
                return payload
            return {"ok": True, "result": payload}
        except Exception as exc:  # noqa: BLE001 - 业务错误统一结构化
            hint = getattr(exc, "hint", "") or ""
            details = getattr(exc, "details", None)
            return {
                "ok": False,
                "error": f"{name}: {exc.__class__.__name__}: {exc}",
                "hint": hint,
                "details": details or {},
            }

    def init(self, goal: str = "", title: str = "") -> dict[str, Any]:
        goal = goal or self.goal
        title = title or self.title
        if self.available:
            result = self._call(
                "project_init",
                lambda: self._svc().project_init(workspace=str(self.workspace), goal=goal, title=title),
            )
            project = result.get("project") or {}
            self._project_id = project.get("project_id", self._project_id)
            return result
        return self._fallback_init(goal, title)

    def contract(
        self, goal_text: str = "", spec_path: str = "", *, force: bool = False
    ) -> dict[str, Any]:
        if self.available:
            result = self._call(
                "project_contract",
                lambda: self._svc().project_contract(
                    workspace=str(self.workspace),
                    goal_text=goal_text,
                    spec_path=spec_path,
                    force=force,
                ),
            )
            return result
        # 降级：本地提取（无冻结/版本管理）
        from .contract import extract_contract

        spec_text = util.read_text(self.workspace / spec_path) if spec_path else ""
        payload = extract_contract(goal_text, spec_text)
        util.write_json(self.workspace / ".dah" / "contract.json", payload)
        return {"ok": True, "degraded": True, **payload, "hint": "guard 不可用：本地降级契约"}

    def plan(self, tasks: list[dict[str, Any]]) -> dict[str, Any]:
        if self.available:
            return self._call(
                "project_plan",
                lambda: self._svc().project_plan(workspace=str(self.workspace), tasks=tasks),
            )
        payload = {"ok": True, "degraded": True, "tasks": tasks}
        util.write_json(self.workspace / ".dah" / "plan.json", payload)
        return payload

    def gate(
        self,
        kind: str = "milestone",
        milestone_seq: int | None = None,
        *,
        keep_env: bool = False,
    ) -> dict[str, Any]:
        if self.available:
            kwargs: dict[str, Any] = {"workspace": str(self.workspace), "kind": kind}
            if milestone_seq is not None:
                kwargs["milestone_seq"] = milestone_seq
            if keep_env:
                kwargs["keep_env"] = True
            return self._call("project_gate", lambda: self._svc().project_gate(**kwargs))
        return self._fallback_gate(kind, milestone_seq)

    def state(self) -> dict[str, Any]:
        if self.available:
            return self._call("project_state", lambda: self._svc().project_state(workspace=str(self.workspace)))
        return {"ok": True, "degraded": True, "workspace": str(self.workspace)}

    def resume(self) -> dict[str, Any]:
        if self.available:
            return self._call("project_resume", lambda: self._svc().project_resume(workspace=str(self.workspace)))
        return {"ok": True, "degraded": True, "next_action": "本地降级模式：按计划逐层实现后调用 gate"}

    def impact(self, changed_files: list[str], *, depth: int = 2) -> dict[str, Any]:
        if self.available:
            return self._call(
                "project_impact",
                lambda: self._svc().project_impact(
                    workspace=str(self.workspace), changed_files=changed_files, depth=depth
                ),
            )
        return {"ok": False, "degraded": True, "hint": "guard 不可用，影响分析降级为空"}

    # ------------------------------------------------------------------
    # 降级实现（无 guard 时至少能验证 编译/pytest/入口/契约文件）
    # ------------------------------------------------------------------
    def _fallback_init(self, goal: str, title: str) -> dict[str, Any]:
        meta = self.workspace / ".dah"
        meta.mkdir(parents=True, exist_ok=True)
        util.write_json(
            meta / "project.json",
            {"workspace": str(self.workspace), "title": title, "goal": goal, "degraded": True},
        )
        return {"ok": True, "degraded": True, "workspace": str(self.workspace), "next_action": "本地降级契约"}

    def _fallback_gate(self, kind: str, milestone_seq: int | None) -> dict[str, Any]:
        started = time.perf_counter()
        checks: list[dict[str, Any]] = []
        contract = util.read_json(self.workspace / ".dah" / "contract.json", {}) or {}
        expected = expected_files(contract)
        missing = [item for item in expected if not (self.workspace / item).is_file()]
        checks.append(
            {
                "name": "contract_files",
                "status": "failed" if missing else "passed",
                "detail": f"缺文件: {', '.join(missing)}" if missing else f"{len(expected)} 个契约文件齐全",
            }
        )
        if not missing:
            compile_result = self._run([paths.find_python(), "-m", "compileall", "-q", "."], timeout=120)
            checks.append(
                {
                    "name": "compile",
                    "status": "passed" if compile_result["ok"] else "failed",
                    "detail": compile_result["stderr"][-800:] or compile_result["stdout"][-800:],
                    "returncode": compile_result["returncode"],
                }
            )
        if (self.workspace / "tests").is_dir():
            pytest_result = self._run([paths.find_python(), "-m", "pytest", "-q"], timeout=180)
            checks.append(
                {
                    "name": "pytest",
                    "status": "passed" if pytest_result["ok"] else "failed",
                    "detail": (pytest_result["stdout"] or pytest_result["stderr"])[-1200:],
                    "returncode": pytest_result["returncode"],
                }
            )
        entry = self._pick_entry()
        if entry:
            entry_result = self._run([paths.find_python(), entry, "--help"], timeout=30)
            checks.append(
                {
                    "name": "entry_smoke",
                    "status": "passed" if entry_result["returncode"] in (0, 2) else "failed",
                    "detail": (entry_result["stdout"] or entry_result["stderr"])[-600:],
                    "returncode": entry_result["returncode"],
                }
            )
        missing_symbols = check_symbols(self.workspace, contract)
        if expected_symbols(contract):
            checks.append(
                {
                    "name": "contract_symbols",
                    "status": "failed" if missing_symbols else "passed",
                    "detail": f"缺符号: {', '.join(missing_symbols)}" if missing_symbols else "符号齐全",
                }
            )
        failed = [item for item in checks if item["status"] == "failed"]
        duration = int((time.perf_counter() - started) * 1000)
        return {
            "ok": not failed,
            "degraded": True,
            "status": "passed" if not failed else "failed",
            "kind": kind,
            "milestone_seq": milestone_seq,
            "checks": checks,
            "failed_checks": [item["name"] for item in failed],
            "attribution": (
                {"category": "gate_failure", "detail": "; ".join(item["detail"] for item in failed)}
                if failed
                else None
            ),
            "duration_ms": duration,
        }

    def _pick_entry(self) -> str:
        for candidate in ("main.py", "app.py", "cli.py", "__main__.py"):
            if (self.workspace / candidate).is_file():
                return candidate
        return ""

    def _run(self, command: list[str], *, timeout: int) -> dict[str, Any]:
        try:
            completed = subprocess.run(
                command,
                cwd=str(self.workspace),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            return {
                "ok": completed.returncode == 0,
                "returncode": completed.returncode,
                "stdout": completed.stdout or "",
                "stderr": completed.stderr or "",
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "returncode": None, "stdout": "", "stderr": f"timeout({timeout}s)"}
        except OSError as exc:
            return {"ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}


def summarize_gate(result: dict[str, Any], *, kind: str = "milestone") -> GateSummary:
    checks = result.get("checks") or []
    failed = [item.get("name", "") for item in checks if item.get("status") == "failed"]
    attribution = result.get("attribution") or {}
    if not isinstance(attribution, dict):
        attribution = {}
    return GateSummary(
        kind=result.get("kind") or kind,
        status=result.get("status") or ("passed" if result.get("ok") else "failed"),
        milestone_seq=result.get("milestone_seq"),
        failed_checks=failed,
        attribution_category=str(attribution.get("category") or ""),
        attribution_files=[str(item) for item in (attribution.get("files") or [])][:20],
        attribution_modules=[str(item) for item in (attribution.get("modules") or [])][:20],
        detail=util.clip(str(result.get("reason") or attribution.get("detail") or ""), 1000),
        duration_ms=int(result.get("duration_ms") or 0),
        run_id=result.get("run_id", ""),
        report_path=result.get("report_path", ""),
    )


def contract_from_guard(result: dict[str, Any]) -> dict[str, Any]:
    """把 guard project_contract 的返回整理成本系统内部契约 dict。"""
    if not isinstance(result, dict) or not result.get("ok"):
        return {}
    payload: dict[str, Any] = {
        "project_id": result.get("project_id", ""),
        "version": result.get("version", 0),
        "frozen": result.get("frozen", False),
        "source": result.get("source", ""),
        "contract_hash": result.get("contract_hash", ""),
        "tech_stack": list(result.get("tech_stack") or []),
        "dependencies": list(result.get("dependencies") or []),
        "cli": list(result.get("cli") or []),
        "quality_rules": list(result.get("quality_rules") or []),
        "warnings": list(result.get("warnings") or []),
        "files": [],
        "symbols": [],
    }
    # guard summary 只给 files/symbols 名字；完整数据在 .guard/contract.json
    contract_path = result.get("contract_path") or ""
    if contract_path and Path(contract_path).is_file():
        full = util.read_json(contract_path, {}) or {}
        payload["files"] = list(full.get("files") or [])
        payload["symbols"] = list(full.get("symbols") or [])
    else:
        payload["files"] = [{"path": item, "role": "", "required": True} for item in result.get("files") or []]
        payload["symbols"] = []
    return payload
