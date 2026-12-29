"""确定性任务执行器（OWNED BY teammate: execution）。

接口：
    class TaskRunner:
        def __init__(self, workspace, *, registry=None, blueprint=None, dry_run=False)
        def run(self, task: TaskCard) -> ToolResult
        def run_layer(self, tasks: list[TaskCard]) -> list[ToolResult]

分派规则（无 LLM，纯查表）：
- write_source/write_test/write_doc/write_entry：调 patterns.generate(task, blueprint)，把返回的
  {path: content} 原子写盘；文件已存在且内容相同则跳过（幂等）；
- verify：按 task.detail["checks"] 调对应工具（compile_py/run_pytest/entry --help/契约符号断言）；
- fix：按 task.detail["actions"] 执行（如重写指定文件、删除错误文件后重生成）；
- custom：task.detail["tool"] + task.detail["kwargs"] 调注册工具。

不写"占位 TODO 内容"冒充完成：生成器不支持的 kind/role 必须返回 ok=False 并说明能力边界。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Iterable

from . import paths, util
from .patterns import generate
from .patterns.generator import public_symbols, unsupported_reasons
from .schemas import TASK_KINDS, Blueprint, TaskCard, ToolResult
from .tools import ToolRegistry, default_registry

#: 生成文件类任务（写盘 + 幂等）。
_WRITE_KINDS: frozenset[str] = frozenset({"write_source", "write_test", "write_doc", "write_entry"})
#: verify 支持的检查类型。
_SUPPORTED_CHECKS: tuple[str, ...] = (
    "contract_files",
    "compile",
    "pytest",
    "entry",
    "symbols",
    "files",
    "tool",
    "import",
)
#: fix 支持的修复动作。
_SUPPORTED_ACTIONS: tuple[str, ...] = ("write", "replace", "delete", "regenerate", "run", "mkdir")


class TaskRunner:
    """确定性任务执行器：每个任务都产出带证据的 ``ToolResult``，永不抛异常。"""

    def __init__(
        self,
        workspace: str | Path,
        *,
        registry: ToolRegistry | None = None,
        blueprint: Blueprint | None = None,
        dry_run: bool = False,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.registry = registry or default_registry(self.workspace)
        self.blueprint = blueprint
        self.dry_run = bool(dry_run)
        self.results: list[ToolResult] = []

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------
    def run(self, task: TaskCard) -> ToolResult:
        """执行单个任务卡；返回 ToolResult（ok=True 表示任务真实完成）。"""

        started = time.perf_counter()
        kind = str(getattr(task, "kind", "") or "")
        try:
            result = self._dispatch(task)
        except BaseException as exc:  # noqa: BLE001 - 执行器不允许把异常抛给驱动器
            result = self._fail(f"runner:{kind or 'unknown'}", f"任务执行异常: {type(exc).__name__}: {exc}")
        result.duration_ms = int((time.perf_counter() - started) * 1000)
        if not result.evidence_id:
            result.evidence_id = util.short_id("ev")
        task.status = "done" if result.ok else "failed"
        self.results.append(result)
        return result

    def run_layer(self, tasks: list[TaskCard]) -> list[ToolResult]:
        """顺序执行同一层的任务（不因单任务失败而中断取证）。"""

        results: list[ToolResult] = []
        for task in tasks or []:
            results.append(self.run(task))
        return results

    # ------------------------------------------------------------------
    # 分派
    # ------------------------------------------------------------------
    def _dispatch(self, task: TaskCard) -> ToolResult:
        kind = str(getattr(task, "kind", "") or "").strip()
        if kind not in TASK_KINDS:
            return self._fail(f"runner:{kind or 'unknown'}", self._capability(f"不支持的任务类型: {kind!r}", TASK_KINDS))
        if kind in _WRITE_KINDS:
            return self._run_write(task, kind)
        if kind == "verify":
            return self._run_verify(task)
        if kind == "fix":
            return self._run_fix(task)
        if kind == "custom":
            return self._run_custom(task)
        return self._fail(f"runner:{kind}", self._capability(f"不能分派的任务类型: {kind!r}", TASK_KINDS))

    # ------------------------------------------------------------------
    # 生成并写盘
    # ------------------------------------------------------------------
    def _run_write(self, task: TaskCard, kind: str) -> ToolResult:
        """按蓝图生成任务文件并原子写盘（内容相同则幂等跳过）。"""

        tool = f"runner:{kind}"
        if self.blueprint is None:
            return self._fail(
                tool,
                "缺少蓝图（blueprint=None）：scaffold 模式不生成业务代码（不伪造完成，请先冻结结构化蓝图）",
                data={"task_id": task.task_id, "kind": kind},
            )
        reasons = unsupported_reasons(self.blueprint)
        if reasons:
            return self._fail(
                tool,
                "生成器能力边界：" + "；".join(reasons[:5]),
                data={"task_id": task.task_id, "kind": kind, "reasons": reasons},
            )
        generated = generate(task, self.blueprint)
        if not generated:
            requested = [str(path) for path in task.files] or [f"role={task.detail.get('role', '')}"]
            return self._fail(
                tool,
                f"生成器未产出任务要求的文件: {', '.join(requested[:8])}"
                "（路径必须属于蓝图 modules；角色必须受支持）",
                data={"task_id": task.task_id, "kind": kind, "requested": requested},
            )
        if self.dry_run:
            return ToolResult(
                tool=tool,
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] 计划写入 {len(generated)} 个文件: {', '.join(sorted(generated))}",
                data={"task_id": task.task_id, "kind": kind, "dry_run": True, "planned": sorted(generated)},
                evidence_id=util.short_id("ev"),
            )
        written: list[str] = []
        unchanged: list[str] = []
        for relative, content in generated.items():
            target, error = self._resolve_target(relative)
            if error:
                return self._fail(tool, error, data={"task_id": task.task_id, "kind": kind})
            if not isinstance(content, str) or not content.strip():
                return self._fail(tool, f"生成内容为空，拒绝写占位文件: {relative}", data={"task_id": task.task_id})
            existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
            if existing == content:
                unchanged.append(relative)
                continue
            try:
                util.write_text(target, content)
            except OSError as exc:
                return self._fail(tool, f"写入失败: {relative}: {exc}", data={"task_id": task.task_id})
            written.append(relative)
        stdout = (
            f"任务 {task.task_id} 写入 {len(written)} 个文件"
            + (f"，幂等跳过 {len(unchanged)} 个" if unchanged else "")
        )
        return ToolResult(
            tool=tool,
            ok=True,
            exit_code=0,
            stdout=stdout,
            files_written=written,
            data={
                "task_id": task.task_id,
                "kind": kind,
                "files_written": written,
                "unchanged": unchanged,
                "idempotent": not written,
            },
            evidence_id=util.short_id("ev"),
        )

    # ------------------------------------------------------------------
    # 验证
    # ------------------------------------------------------------------
    def _run_verify(self, task: TaskCard) -> ToolResult:
        """按 checks 执行验收检查；全部通过才 ok=True。"""

        checks = self._task_checks(task)
        if not checks:
            return self._fail(
                "runner:verify",
                "verify 任务缺少 checks（无法确定验收内容，拒绝'看起来完成'）",
                data={"task_id": task.task_id},
            )
        if self.dry_run:
            return ToolResult(
                tool="runner:verify",
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] 计划执行 {len(checks)} 项检查",
                data={"task_id": task.task_id, "dry_run": True, "checks": checks},
                evidence_id=util.short_id("ev"),
            )
        details: list[dict[str, Any]] = []
        failed: list[str] = []
        outputs: list[str] = []
        errors: list[str] = []
        for raw in checks:
            normalized = self._normalize_check(raw)
            if normalized is None:
                return self._fail(
                    "runner:verify",
                    self._capability(f"不支持的检查项: {raw!r}", _SUPPORTED_CHECKS),
                    data={"task_id": task.task_id, "check": raw},
                )
            result = self._run_check(normalized)
            details.append(
                {
                    "type": normalized.get("type"),
                    "ok": result.ok,
                    "exit_code": result.exit_code,
                    "evidence_id": result.evidence_id,
                    "stderr": util.clip(result.stderr, 400),
                }
            )
            if result.stdout:
                outputs.append(result.stdout)
            if not result.ok:
                failed.append(str(normalized.get("type")))
                if result.stderr:
                    errors.append(f"[{normalized.get('type')}] {result.stderr}")
        ok = not failed
        return ToolResult(
            tool="runner:verify",
            ok=ok,
            exit_code=0 if ok else 1,
            stdout=util.clip("\n".join(outputs), 20_000),
            stderr="\n".join(errors),
            data={"task_id": task.task_id, "checks": details, "failed": failed},
            evidence_id=util.short_id("ev"),
        )

    def _task_checks(self, task: TaskCard) -> list[Any]:
        """从 detail 取 checks（兼容单 dict 与便捷字段）。"""

        detail = task.detail or {}
        raw = detail.get("checks")
        if isinstance(raw, (list, tuple)):
            return [item for item in raw if item is not None]
        if isinstance(raw, dict):
            return [raw]
        if isinstance(raw, str):
            return [raw]
        convenience: list[Any] = []
        if detail.get("symbols"):
            convenience.append({"type": "symbols", "symbols": detail["symbols"]})
        if detail.get("files"):
            convenience.append({"type": "files", "paths": detail["files"]})
        if detail.get("entry"):
            convenience.append({"type": "entry", "path": detail["entry"]})
        return convenience

    def _normalize_check(self, raw: Any) -> dict[str, Any] | None:
        """归一化检查项：支持字符串简写与 dict 显式声明。"""

        if isinstance(raw, str):
            text = raw.strip().lower()
            if not text:
                return None
            if text in ("compile", "compile_py", "compileall") or text.startswith("compile"):
                return {"type": "compile"}
            if text.startswith("pytest") or text in ("run_pytest", "tests"):
                path_match = re.search(r"(?:pytest|run_pytest)\s*[:= ]\s*([\w./-]+)", text)
                return {"type": "pytest", "path": path_match.group(1) if path_match else "tests"}
            if "contract" in text and "file" in text:
                return {"type": "contract_files"}
            if "entry" in text or "--help" in text or "help" in text:
                return {"type": "entry", "args": ["--help"]}
            if "symbol" in text or "contract" in text:
                return {"type": "symbols"}
            if "file" in text or "exists" in text:
                return {"type": "files"}
            if text.startswith("import"):
                return {"type": "import"}
            return None
        if isinstance(raw, dict):
            payload = dict(raw)
            type_name = str(payload.get("type") or payload.get("kind") or payload.get("check") or "").strip().lower()
            aliases = {
                "compile_py": "compile",
                "compileall": "compile",
                "run_pytest": "pytest",
                "tests": "pytest",
                "entry_smoke": "entry",
                "help": "entry",
                "contract": "symbols",
                "contract_symbols": "symbols",
                "symbol": "symbols",
                "exists": "files",
                "custom": "tool",
                "integration": "import",
                "integration_import": "import",
                "contract_file": "contract_files",
                "files_exist": "contract_files",
            }
            type_name = aliases.get(type_name, type_name)
            payload["type"] = type_name
            return payload
        return None

    def _run_check(self, check: dict[str, Any]) -> ToolResult:
        """执行单项检查（全部通过 registry 工具，留 evidence）。"""

        check_type = str(check.get("type") or "")
        if check_type == "contract_files":
            raw_paths = check.get("paths") or check.get("files")
            if not raw_paths and self.blueprint is not None:
                raw_paths = list(self.blueprint.modules)
            if not raw_paths:
                return self._fail(
                    "contract_files",
                    "contract_files 检查缺少文件清单（runner 未收到契约/蓝图）",
                    data={"check": check},
                )
            return self._check_files({"paths": raw_paths})
        if check_type == "compile":
            return self.registry.call("compile_py", path=str(check.get("path") or "."))
        if check_type == "pytest":
            return self.registry.call(
                "run_pytest",
                path=str(check.get("path") or "tests"),
                timeout=float(check.get("timeout") or 180),
            )
        if check_type == "entry":
            return self._check_entry(check)
        if check_type == "symbols":
            return self._check_symbols(check)
        if check_type == "files":
            return self._check_files(check)
        if check_type == "tool":
            tool_name = str(check.get("tool") or "").strip()
            if not tool_name:
                return self._fail("runner:verify", "tool 检查缺少 tool 名称", data={"check": check})
            kwargs = check.get("kwargs") or {}
            return self.registry.call(tool_name, **dict(kwargs))
        if check_type == "import":
            return self._check_import(check)
        return self._fail("runner:verify", self._capability(f"不支持的检查类型: {check_type!r}", _SUPPORTED_CHECKS))

    def _check_entry(self, check: dict[str, Any]) -> ToolResult:
        """入口冒烟：``python <entry> --help``，比对期望退出码。"""

        entry = str(check.get("entry") or check.get("path") or (self.blueprint.cli.entry if self.blueprint else "main.py"))
        args = [str(item) for item in (check.get("args") or ["--help"])]
        expect = int(check.get("expect_code", check.get("expect_exit", 0)))
        command = [paths.find_python(), entry, *args]
        result = self.registry.call("run_shell", command=command, timeout=float(check.get("timeout") or 60))
        if result.ok and result.exit_code is not None and expect != 0:
            result.ok = result.exit_code == expect
            if not result.ok:
                result.stderr = f"入口退出码 {result.exit_code} != 期望 {expect}"
        elif not result.ok and result.exit_code == expect:
            result.ok = True
            result.stderr = ""
        result.tool = "entry"
        return result

    def _check_symbols(self, check: dict[str, Any]) -> ToolResult:
        """契约公开符号 AST 断言：符号必须真实存在于声明的文件里。"""

        expected = self._expected_symbols(check)
        if not expected:
            return self._fail(
                "runner:verify",
                "symbols 检查没有可断言的符号（缺少 blueprint interfaces / detail.symbols）",
                data={"check": check},
            )
        files = self._candidate_python_files(check)
        index: list[dict[str, str]] = []
        for path in files:
            result = self.registry.call("py_ast_symbols", path=path)
            if not result.ok:
                continue
            for symbol in result.data.get("symbols") or []:
                index.append(
                    {
                        "file": str(symbol.get("file") or path),
                        "name": str(symbol.get("name") or ""),
                        "kind": str(symbol.get("kind") or ""),
                    }
                )
        missing: list[str] = []
        for item in expected:
            name = str(item.get("name") or "")
            kind = str(item.get("kind") or "")
            file = str(item.get("file") or "")
            matched = any(
                entry["name"] == name
                and (not kind or entry["kind"] == kind)
                and (not file or entry["file"] == file)
                for entry in index
            )
            if not matched:
                missing.append(f"{file + ':' if file else ''}{name}")
        ok = not missing
        return ToolResult(
            tool="symbols",
            ok=ok,
            exit_code=0 if ok else 1,
            stdout=f"契约符号检查通过（{len(expected)} 个）" if ok else f"缺失契约符号: {', '.join(missing[:12])}",
            stderr="" if ok else f"缺失契约符号: {', '.join(missing[:12])}",
            data={"missing": missing, "expected": expected},
            evidence_id=util.short_id("ev"),
        )

    def _expected_symbols(self, check: dict[str, Any]) -> list[dict[str, str]]:
        raw = check.get("symbols") or check.get("expected") or []
        expected: list[dict[str, str]] = []
        if isinstance(raw, dict):
            raw = [raw]
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    expected.append({"name": item.strip(), "kind": "", "file": ""})
                elif isinstance(item, dict) and item.get("name"):
                    expected.append(
                        {
                            "name": str(item["name"]),
                            "kind": str(item.get("kind") or ""),
                            "file": str(item.get("file") or "").replace("\\", "/"),
                        }
                    )
        if expected:
            return expected
        if self.blueprint is not None:
            return [
                {"name": str(item.get("name") or ""), "kind": str(item.get("kind") or ""), "file": str(item.get("file") or "")}
                for item in public_symbols(self.blueprint)
                if item.get("name")
            ]
        return []

    def _candidate_python_files(self, check: dict[str, Any]) -> list[str]:
        """符号检查候选文件：显式 files > task.files > 工作区全部 .py（排除缓存/虚拟环境）。"""

        candidates: list[str] = []
        raw_files = check.get("files") or check.get("paths") or []
        if isinstance(raw_files, dict):
            raw_files = list(raw_files)
        if isinstance(raw_files, list):
            candidates.extend(str(item).replace("\\", "/") for item in raw_files if str(item).strip())
        if not candidates:
            candidates.extend(
                str(path.relative_to(self.workspace)).replace("\\", "/")
                for path in sorted(self.workspace.rglob("*.py"))
                if not any(part in {".git", "__pycache__", ".venv", "venv", ".guard", "data"} for part in path.parts)
            )
        seen: set[str] = set()
        result: list[str] = []
        for item in candidates:
            normalized = item.lstrip("./")
            if normalized and normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return result

    def _check_files(self, check: dict[str, Any]) -> ToolResult:
        """文件存在性检查。"""

        raw = check.get("paths") or check.get("files") or []
        if isinstance(raw, str):
            raw = [raw]
        paths_list = [str(item) for item in raw if str(item).strip()]
        if not paths_list:
            return self._fail("runner:verify", "files 检查缺少 paths", data={"check": check})
        missing: list[str] = []
        for relative in paths_list:
            target, error = self._resolve_target(relative)
            if error or not target.is_file():
                missing.append(relative)
        ok = not missing
        return ToolResult(
            tool="files",
            ok=ok,
            exit_code=0 if ok else 1,
            stdout=f"文件检查通过（{len(paths_list)} 个）" if ok else f"缺失文件: {', '.join(missing)}",
            stderr="" if ok else f"缺失文件: {', '.join(missing)}",
            data={"missing": missing},
            evidence_id=util.short_id("ev"),
        )

    def _check_import(self, check: dict[str, Any]) -> ToolResult:
        """集成 import 检查：``python -c "import <module>"``（可批量）。"""

        modules = check.get("modules")
        if isinstance(modules, str):
            modules = [modules]
        if not modules:
            modules = [
                str(path.relative_to(self.workspace))[:-3].replace("\\", "/").replace("/", ".")
                for path in sorted(self.workspace.rglob("*.py"))
                if path.name != "__init__.py"
                and not any(part in {".git", "__pycache__", ".venv", "venv", ".guard", "data"} for part in path.parts)
            ]
        modules = [str(item).strip() for item in modules if str(item).strip()]
        if not modules:
            return self._fail("runner:verify", "import 检查没有可导入模块")
        ok = True
        failed: list[str] = []
        for module in modules:
            script = f"import importlib; importlib.import_module({module!r}); print('IMPORT_OK {module}')"
            result = self.registry.call("run_shell", command=[paths.find_python(), "-c", script], timeout=60)
            if not result.ok:
                ok = False
                failed.append(f"{module}: {(result.stderr or result.stdout).strip()[:300]}")
        return ToolResult(
            tool="import",
            ok=ok,
            exit_code=0 if ok else 1,
            stdout=f"集成 import 通过（{len(modules)} 个模块）" if ok else "",
            stderr="\n".join(failed),
            data={"modules": modules, "failed": failed},
            evidence_id=util.short_id("ev"),
        )

    # ------------------------------------------------------------------
    # 修复
    # ------------------------------------------------------------------
    def _run_fix(self, task: TaskCard) -> ToolResult:
        """按 actions 执行确定性修复（写/替换/删除/重生成/调工具/建目录）。"""

        raw_actions = (task.detail or {}).get("actions")
        if isinstance(raw_actions, dict):
            raw_actions = [raw_actions]
        actions = [item for item in (raw_actions or []) if isinstance(item, (dict, str))]
        if not actions:
            return self._fail(
                "runner:fix",
                "fix 任务缺少 actions（拒绝猜测式修复）",
                data={"task_id": task.task_id},
            )
        if self.dry_run:
            return ToolResult(
                tool="runner:fix",
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] 计划执行 {len(actions)} 个修复动作",
                data={"task_id": task.task_id, "dry_run": True, "actions": actions},
                evidence_id=util.short_id("ev"),
            )
        written: list[str] = []
        details: list[dict[str, Any]] = []
        errors: list[str] = []
        for raw in actions:
            normalized = self._normalize_action(raw)
            if normalized is None:
                return self._fail(
                    "runner:fix",
                    self._capability(f"不支持的修复动作: {raw!r}", _SUPPORTED_ACTIONS),
                    data={"task_id": task.task_id, "action": raw},
                )
            result = self._apply_action(task, normalized)
            details.append({"action": normalized.get("action"), "ok": result.ok, "stdout": util.clip(result.stdout, 300)})
            written.extend(result.files_written)
            if not result.ok:
                errors.append(f"[{normalized.get('action')}] {result.stderr}")
        ok = not errors
        return ToolResult(
            tool="runner:fix",
            ok=ok,
            exit_code=0 if ok else 1,
            stdout=f"修复动作 {len(actions)} 个，成功 {len(actions) - len(errors)} 个",
            stderr="\n".join(errors),
            files_written=written,
            data={"task_id": task.task_id, "actions": details},
            evidence_id=util.short_id("ev"),
        )

    def _normalize_action(self, raw: Any) -> dict[str, Any] | None:
        """归一化修复动作（支持字符串简写 ``delete:path``）。"""

        if isinstance(raw, str):
            text = raw.strip()
            if ":" not in text:
                return None
            name, _, target = text.partition(":")
            action = name.strip().lower()
            if action == "delete":
                return {"action": "delete", "paths": [target.strip()]}
            if action == "mkdir":
                return {"action": "mkdir", "paths": [target.strip()]}
            return None
        if not isinstance(raw, dict):
            return None
        payload = dict(raw)
        action = str(payload.get("action") or payload.get("type") or "").strip().lower()
        aliases = {"rewrite": "write", "regenerate_file": "regenerate", "regen": "regenerate", "tool": "run"}
        action = aliases.get(action, action)
        payload["action"] = action
        return payload if action in _SUPPORTED_ACTIONS else None

    def _apply_action(self, task: TaskCard, action: dict[str, Any]) -> ToolResult:
        action_name = str(action.get("action") or "")
        if action_name == "write":
            relative = str(action.get("path") or "").strip()
            content = action.get("content")
            if not relative or not isinstance(content, str):
                return self._fail("fix:write", "write 动作需要 path + str content", data={"action": action})
            return self._write_content(relative, content)
        if action_name == "replace":
            relative = str(action.get("path") or "").strip()
            old = str(action.get("old") or "")
            new = str(action.get("new") or "")
            if not relative or not old:
                return self._fail("fix:replace", "replace 动作需要 path + old", data={"action": action})
            target, error = self._resolve_target(relative)
            if error:
                return self._fail("fix:replace", error)
            if not target.is_file():
                return self._fail("fix:replace", f"文件不存在: {relative}")
            text = target.read_text(encoding="utf-8", errors="replace")
            if old not in text:
                return self._fail("fix:replace", f"未找到待替换文本: {relative}: {old[:120]}")
            return self._write_content(relative, text.replace(old, new, 1))
        if action_name == "delete":
            return self._delete_paths(action)
        if action_name == "regenerate":
            return self._regenerate(task, action)
        if action_name == "run":
            tool_name = str(action.get("tool") or action.get("name") or "").strip()
            if not tool_name:
                return self._fail("fix:run", "run 动作缺少 tool 名称", data={"action": action})
            kwargs = action.get("kwargs") or {}
            return self.registry.call(tool_name, **dict(kwargs))
        if action_name == "mkdir":
            created: list[str] = []
            for relative in self._action_paths(action):
                target, error = self._resolve_target(relative)
                if error:
                    return self._fail("fix:mkdir", error)
                try:
                    target.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    return self._fail("fix:mkdir", f"建目录失败: {relative}: {exc}")
                created.append(relative)
            return ToolResult(tool="fix:mkdir", ok=True, exit_code=0, stdout=f"已创建 {len(created)} 个目录", files_written=created, evidence_id=util.short_id("ev"))
        return self._fail("runner:fix", self._capability(f"不支持的修复动作: {action_name!r}", _SUPPORTED_ACTIONS))

    def _regenerate(self, task: TaskCard, action: dict[str, Any]) -> ToolResult:
        """按蓝图重新生成指定文件（无蓝图时明确失败）。"""

        if self.blueprint is None:
            return self._fail("fix:regenerate", "缺少蓝图：无法重新生成文件内容（不伪造修复）")
        paths_list = self._action_paths(action) or [str(item) for item in task.files]
        if not paths_list:
            return self._fail("fix:regenerate", "regenerate 动作缺少 paths，且任务没有 files")
        sub_task = TaskCard(
            task_id=task.task_id,
            title=task.title,
            kind="write_source",
            files=paths_list,
            detail=dict(task.detail or {}),
        )
        generated = generate(sub_task, self.blueprint)
        if not generated:
            return self._fail(
                "fix:regenerate",
                f"蓝图无法生成这些文件: {', '.join(paths_list)}（检查 modules/角色/路径是否合法）",
            )
        written: list[str] = []
        for relative, content in generated.items():
            result = self._write_content(relative, content)
            if not result.ok:
                return result
            written.extend(result.files_written)
        return ToolResult(tool="fix:regenerate", ok=True, exit_code=0, stdout=f"已重新生成 {len(written)} 个文件", files_written=written, evidence_id=util.short_id("ev"))

    def _delete_paths(self, action: dict[str, Any]) -> ToolResult:
        deleted: list[str] = []
        missing: list[str] = []
        for relative in self._action_paths(action):
            target, error = self._resolve_target(relative)
            if error:
                return self._fail("fix:delete", error)
            if not target.exists():
                missing.append(relative)
                continue
            try:
                if target.is_dir():
                    import shutil

                    shutil.rmtree(target)
                else:
                    target.unlink()
            except OSError as exc:
                return self._fail("fix:delete", f"删除失败: {relative}: {exc}")
            deleted.append(relative)
        return ToolResult(
            tool="fix:delete",
            ok=True,
            exit_code=0,
            stdout=f"已删除 {len(deleted)} 个路径" + (f"，不存在 {len(missing)} 个" if missing else ""),
            files_written=[],
            data={"deleted": deleted, "missing": missing},
            evidence_id=util.short_id("ev"),
        )

    @staticmethod
    def _action_paths(action: dict[str, Any]) -> list[str]:
        raw = action.get("paths") or action.get("path") or []
        if isinstance(raw, str):
            raw = [raw]
        return [str(item).strip() for item in raw if str(item).strip()]

    # ------------------------------------------------------------------
    # 自定义工具任务
    # ------------------------------------------------------------------
    def _run_custom(self, task: TaskCard) -> ToolResult:
        """调用注册的确定性工具（能力边界由工具注册表决定）。"""

        detail = task.detail or {}
        tool_name = str(detail.get("tool") or detail.get("name") or "").strip()
        if not tool_name:
            return self._fail("runner:custom", "custom 任务缺少 detail['tool']", data={"task_id": task.task_id})
        if self.registry.get(tool_name) is None:
            return self._fail(
                "runner:custom",
                f"未注册的工具: {tool_name}（可用: {', '.join(self.registry.names)}）",
                data={"task_id": task.task_id, "tool": tool_name},
            )
        kwargs = detail.get("kwargs") or detail.get("args") or {}
        if not isinstance(kwargs, dict):
            return self._fail("runner:custom", "detail['kwargs'] 必须是 dict", data={"task_id": task.task_id})
        if self.dry_run:
            return ToolResult(
                tool="runner:custom",
                ok=True,
                exit_code=0,
                stdout=f"[dry-run] 计划调用工具 {tool_name}",
                data={"task_id": task.task_id, "tool": tool_name, "kwargs": kwargs, "dry_run": True},
                evidence_id=util.short_id("ev"),
            )
        return self.registry.call(tool_name, **dict(kwargs))

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _write_content(self, relative: str, content: str) -> ToolResult:
        """原子写单个文件（路径必须位于 workspace 内）。"""

        target, error = self._resolve_target(relative)
        if error:
            return self._fail("fix:write", error)
        if not isinstance(content, str) or not content.strip():
            return self._fail("fix:write", f"拒绝写入空内容（防止占位文件）: {relative}")
        try:
            util.write_text(target, content)
        except OSError as exc:
            return self._fail("fix:write", f"写入失败: {relative}: {exc}")
        return ToolResult(
            tool="fix:write",
            ok=True,
            exit_code=0,
            stdout=f"已写入 {relative}",
            files_written=[relative],
            evidence_id=util.short_id("ev"),
        )

    def _resolve_target(self, relative: str) -> tuple[Path, str]:
        """把任务文件路径解析到 workspace 内；越界/绝对路径返回错误说明。"""

        text = str(relative or "").strip().replace("\\", "/")
        if not text:
            return self.workspace, "文件路径为空"
        if Path(text).is_absolute():
            return self.workspace, f"拒绝绝对路径: {relative}"
        if ".." in Path(text).parts:
            return self.workspace, f"拒绝越界路径: {relative}"
        target = (self.workspace / text).resolve()
        try:
            target.relative_to(self.workspace)
        except ValueError:
            return self.workspace, f"拒绝越界路径: {relative}"
        return target, ""

    def _fail(self, tool: str, message: str, *, data: dict[str, Any] | None = None) -> ToolResult:
        return ToolResult(
            tool=tool,
            ok=False,
            exit_code=1,
            stderr=message,
            data=data or {},
            evidence_id=util.short_id("ev"),
        )

    @staticmethod
    def _capability(prefix: str, supported: Iterable[str]) -> str:
        return f"{prefix}（支持: {', '.join(supported)}）"


__all__ = ["TaskRunner"]
