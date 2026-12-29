"""项目驱动器：把「规格确认书」变成真实交付物，并用确定性门禁验收。

OWNED BY Lead。流程（每步都有结构化证据）：

    init      写 SPEC.md + guard.project_init
    contract  guard.project_contract（需求→文件/接口/CLI/依赖 契约，冻结哈希）
    plan      planner.plan_project（契约→TaskCard DAG）+ guard.project_plan（里程碑分层）
    execute   按层执行任务（patterns 确定性生成代码），每层后 gate(milestone=N)
    repair    门禁失败 → diagnose 归因 → 有界修复（≤max_repairs）→ 重跑同一里程碑
    cleanroom 全部里程碑通过 → guard 一次性干净环境终验（可选但建议）
    done      记录 L0 轨迹 → L1 经验 → 组装交付报告（只引用证据）

v0.2 增强（大项目）：
- **断点续传**：`.dah/state.json` 状态机（bigproject.state），失败/中断后 `run --resume`
  从下一个未通过里程碑继续；spec/plan 漂移时拒绝续传并说明原因。
- **先推理再执行**：`reason.critique_spec` 在开工前评审规格（缺目标/验收/约束冲突/模糊词），
  结果落盘 `.dah/spec_critique.json` 并进入 next_actions（不阻塞，但如实暴露风险）。
- **失败深度归因**：门禁失败除 `diagnose` 快路径外，再跑 `reason.analyze_gate`
  （证据图 + 规则链 + 溯因 + 最小诊断集 + 下一步探针），落盘 `.dah/reason_L*.json`。

终态只有两种：success（全部门禁真实通过）/ failed（明确失败原因与下一步），
不存在"看起来完成"。这是本系统对 LLM 自由发挥的核心替代：能力边界由门禁定义。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import contract as contract_mod
from . import paths, planner, util
from .assemble import delivery_report
from .bigproject.state import ProjectStateStore, load_plan_snapshot
from .diagnose import diagnose_gate, repair_actions
from .experience import ExperienceStore
from .guard_bridge import GuardBridge, contract_from_guard, summarize_gate
from .patterns import catalog, generate, parse_blueprint, validate_blueprint
from .runner import TaskRunner
from .schemas import (
    Blueprint,
    Evidence,
    GateSummary,
    Plan,
    ProjectResult,
    SpecDoc,
    TaskCard,
    Trajectory,
)


class ProjectDriver:
    """确定性项目驱动器（单线程、可重入、断点信息全部落盘）。"""

    def __init__(
        self,
        workspace: str | Path,
        spec: SpecDoc,
        *,
        blueprint: Blueprint | None = None,
        cleanroom: bool = False,
        max_repairs: int = 2,
        use_context: bool = True,
        spec_text: str = "",
        reporter=None,
        resume: bool = False,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.spec = spec
        self.blueprint = blueprint
        self.cleanroom = cleanroom
        self.max_repairs = max(0, int(max_repairs))
        self.use_context = use_context
        self.reporter = reporter or (lambda message: None)
        self.spec_md = spec_text or ""
        self.resume = bool(resume)
        self.bridge = GuardBridge(self.workspace, goal=spec.goal, title=spec.project_key or self.workspace.name)
        self.result = ProjectResult(
            project_key=spec.project_key or self.workspace.name,
            workspace=str(self.workspace),
            phase="init",
        )
        self.state = ProjectStateStore(self.workspace, project_key=self.result.project_key)
        self.plan: Plan | None = None
        self.contract: dict[str, Any] = {}
        self.tasks: dict[str, TaskCard] = {}
        self._evidence: list[Evidence] = []
        self._started = time.perf_counter()
        self._context_store = None
        self._ledger = None
        self._experience: ExperienceStore | None = None
        self.critique: dict[str, Any] = {}
        self.resume_info: dict[str, Any] | None = None
        self._already_done = False
        self._thoughts: Any = None
        self._lesson_hits: list[dict[str, Any]] = []
        self._repair_files: set[str] = set()

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------
    def run(self) -> ProjectResult:
        self._already_done = False
        try:
            self._context_setup()
            if self.resume:
                fast = self._resume_fast_path()
                if fast is not None:
                    self._already_done = True
                    return self.result
            self._state("init", status="running")
            self.critique = self._critique_spec()
            findings = len(self.critique.get("findings") or [])
            self._thought(
                "critique",
                "规格评审",
                f"{findings} 条发现（缺目标/验收/约束冲突/模糊词/不可测）",
                decision=f"score={self.critique.get('score')}" if self.critique else "评审不可用（降级）",
                data={"findings": findings},
            )
            resumed = self._try_resume() if self.resume else None
            completed: set[int] = set()
            if resumed is None:
                self._phase_init()
                self.state.bind_spec(self.spec_md)
                self.contract = self._phase_contract()
                self.state.bind_contract(self.result.contract_hash)
                self._phase_plan()
                if self.plan is not None:
                    self.state.bind_plan(self.plan)
            else:
                completed = {int(seq) for seq in (resumed.get("completed_milestones") or [])}
                self.reporter(
                    f"resume: 从 L{resumed.get('resume_from')} 继续"
                    f"（已完成 {sorted(completed)}，失败 {resumed.get('failed_milestones')}）"
                )
                self.result.next_actions.append(f"断点续传: {resumed.get('next_action')}")
            self._phase_execute_and_gate(completed=completed)
            if self.result.status == "success" and self.cleanroom:
                self._phase_cleanroom()
            if self.result.status == "success":
                self.result.phase = "done"
            else:
                self.result.phase = "failed"
        except Exception as exc:  # noqa: BLE001 - 驱动器不允许把异常抛给上层
            self.result.status = "failed"
            self.result.phase = "failed"
            self.result.next_actions = [f"驱动器内部错误: {type(exc).__name__}: {exc}", "查看 .dah/status.json"]
        finally:
            if not self._already_done:
                self.result.duration_ms = int((time.perf_counter() - self._started) * 1000)
            try:
                if not self._already_done:
                    self._finalize()
            except Exception:  # noqa: BLE001
                pass
            self._close_stores()
        return self.result

    def _close_stores(self) -> None:
        """关闭 SQLite 句柄（Windows 上不关闭会锁住 .dah/context.db，影响清理/复跑）。"""
        for name in ("_context_store", "_experience"):
            store = getattr(self, name, None)
            if store is not None:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass
                setattr(self, name, None)

    # ------------------------------------------------------------------
    # v0.3：思考流 / 反思经验
    # ------------------------------------------------------------------
    def _thought(
        self,
        kind: str,
        title: str,
        detail: str = "",
        *,
        evidence: Any = (),
        decision: str = "",
        confidence: float | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """写一条思考步骤（旁路审计：不可用不影响交付）。"""
        try:
            if self._thoughts is None:
                from .think import ThoughtTrace

                self._thoughts = ThoughtTrace(workspace=self.workspace)
            self._thoughts.step(
                kind,
                title,
                detail,
                evidence=evidence,
                decision=decision,
                confidence=confidence,
                data=data,
            )
        except Exception:  # noqa: BLE001 - 思考流是旁路
            pass

    def _thoughts_flush(self) -> None:
        try:
            if self._thoughts is not None:
                self._thoughts.flush()
        except Exception:  # noqa: BLE001
            pass

    def _recall_lessons(self) -> None:
        """开工前召回历史经验（失败→修复沉淀），命中就写进思考流与下一步。"""
        try:
            from .reflection import LessonStore

            store = LessonStore()
            try:
                lessons = store.recall(task_type="build_project", limit=5)
            finally:
                store.close()
        except Exception:  # noqa: BLE001 - 经验库不可用/未实现时静默降级
            return
        for lesson in lessons[:3]:
            payload = lesson.to_dict() if hasattr(lesson, "to_dict") else dict(lesson)
            self._lesson_hits.append(payload)
            self._thought(
                "memory",
                f"召回经验: {payload.get('error_class') or '历史经验'}",
                str(payload.get("root_cause") or "")[:300],
                decision=f"预防: {payload.get('fix') or ''}"[:250],
                data={"lesson_id": payload.get("id"), "hits": payload.get("hits")},
            )
        if lessons:
            self.reporter(f"经验召回: {len(lessons)} 条历史经验（见 .dah/thoughts.jsonl）")

    def _run_lesson_probes(self, seq: int) -> None:
        """生成后按历史经验跑确定性检查项（命中只告警，不改代码、不伪造门禁）。"""
        try:
            from .reflection import run_probes

            report = run_probes(self.workspace)
        except Exception:  # noqa: BLE001
            return
        findings = list(report.get("findings") or [])
        if not findings:
            self._thought(
                "probe",
                f"L{seq} 经验检查项",
                f"检查 {report.get('checked', 0)} 项，无命中",
                decision="历史风险模式未出现（预防有效）",
            )
            return
        self.reporter(f"  L{seq} 经验检查项命中 {len(findings)} 处历史风险模式")
        for finding in findings[:5]:
            message = f"L{seq} 经验检查: {finding.get('message') or finding.get('name')}"
            self.result.next_actions.append(message)
            self._add_evidence("probe", f"lesson:{finding.get('lesson_id')}", str(finding)[:600])
        self._thought(
            "probe",
            f"L{seq} 经验检查项命中",
            f"检查 {report.get('checked', 0)} 项，命中 {len(findings)} 项",
            evidence=[finding.get("message") for finding in findings[:3]],
            decision="提示先修这些模式，再跑门禁",
        )

    def _record_repair_lesson(
        self,
        *,
        seq: int,
        diagnosis: Any,
        gate: GateSummary,
        error_text: str,
        fix_actions: list[str] | None = None,
    ) -> None:
        """门禁失败→修复成功：沉淀一条结构化经验（只记录真实证据）。"""
        try:
            from .reflection import LessonStore, extract_lesson

            actions = list(fix_actions or []) or list(getattr(diagnosis, "suggested_actions", []) or [])
            lesson = extract_lesson(
                error_text=error_text,
                diagnosis=diagnosis,
                fix_actions=actions,
                files_changed=sorted(self._repair_files),
                gate_passed=str(gate.status) == "passed",
                project_key=self.result.project_key,
            )
            store = LessonStore()
            try:
                lesson_id = store.record(lesson)
            finally:
                store.close()
            payload = lesson.to_dict() if hasattr(lesson, "to_dict") else dict(lesson)
            self._thought(
                "lesson",
                f"L{seq} 沉淀经验 {lesson_id}",
                str(payload.get("root_cause") or "")[:300],
                decision=f"预防检查项: {payload.get('fix') or ''}"[:250],
                data={"lesson_id": lesson_id, "error_class": payload.get("error_class")},
            )
            self.result.next_actions.append(f"已沉淀经验 {lesson_id}（同类问题会变成自动检查项）")
        except Exception:  # noqa: BLE001 - 经验沉淀失败不阻塞交付
            pass

    # ------------------------------------------------------------------
    # v0.2：断点续传 / 规格评审 / 状态机
    # ------------------------------------------------------------------
    def _state(self, phase: str, *, status: str | None = None, next_action: str = "") -> None:
        """状态机写盘：失败只降级不阻塞交付（状态是旁路审计，不是主流程）。"""
        try:
            self.state.transition(phase, status=status, next_action=next_action)
        except Exception:  # noqa: BLE001
            pass

    def _critique_spec(self) -> dict[str, Any]:
        """开工前用确定性规则评审规格（缺目标/验收/约束冲突/模糊词/不可测）。"""
        try:
            from . import spec as spec_mod
            from .reason import critique_spec

            markdown = self.spec_md or spec_mod.to_markdown(self.spec)
            self.spec_md = markdown
            critique = critique_spec(markdown)
        except Exception as exc:  # noqa: BLE001 - 推理层不可用不阻塞交付
            self.reporter(f"  spec critique 不可用（降级继续）: {type(exc).__name__}: {exc}")
            return {}
        self._json_write("spec_critique.json", critique)
        findings = critique.get("findings") or []
        severe = [item for item in findings if str(item.get("severity")) in ("high", "fatal", "严重", "高")]
        if severe:
            self.reporter(f"  spec critique: {len(severe)} 个高严重度问题（见 .dah/spec_critique.json）")
            for item in severe[:3]:
                message = str(item.get("message") or item.get("code") or "")
                if message:
                    self.result.next_actions.append(f"规格问题: {message}")
        return critique if isinstance(critique, dict) else {}

    def _try_resume(self) -> dict[str, Any] | None:
        """尝试从 .dah/state.json 断点续传；条件不满足返回 None（走完整流程）。"""
        try:
            info = self.state.resume_plan()
        except Exception:  # noqa: BLE001
            return None
        if not info or not info.get("plan_id"):
            return None
        if info.get("status") == "success" or info.get("phase") == "done":
            self.reporter("resume: 项目已是 success（无需重复执行；如需重验用 dah gate）")
            return None
        plan_payload = util.read_json(self.workspace / ".dah" / "plan.json", None)
        if not plan_payload:
            self.reporter("resume: 缺少 .dah/plan.json，无法续传")
            return None
        try:
            plan = load_plan_snapshot(self.workspace) or Plan.from_dict(plan_payload)
            plan.tasks = [task if isinstance(task, TaskCard) else TaskCard.from_dict(task) for task in plan.tasks]
        except Exception as exc:  # noqa: BLE001
            self.reporter(f"resume: plan.json 解析失败（{type(exc).__name__}），从头重跑")
            return None
        contract = util.read_json(self.workspace / ".dah" / "contract.json", {}) or {}
        try:
            drift = self.state.check_drift(self.spec_md, plan)
        except Exception:  # noqa: BLE001
            drift = {"drifted": False, "detail": "drift 检测不可用"}
        if drift.get("spec_changed") or drift.get("plan_changed"):
            self.reporter(f"resume 拒绝：检测到漂移（{drift.get('detail')}），从头重跑")
            self._json_write("resume_rejected.json", drift)
            return None
        self.plan = plan
        self.contract = dict(contract)
        self.result.plan_id = plan.plan_id
        self.result.contract_hash = str(contract.get("contract_hash") or "")
        self.tasks = {task.task_id: task for task in plan.tasks}
        if drift.get("files_changed"):
            self.reporter("resume: 工作区文件自上次运行后有改动（按修复流程继续；建议先看影响面）")
            self.result.next_actions.append("工作区有改动：建议先跑 dah big impact 评估影响面，再重跑门禁")
        self._json_write("resume.json", {"resumed": True, "info": info, "drift": drift})
        self.resume_info = info
        return info

    def _resume_fast_path(self) -> dict[str, Any] | None:
        """项目已交付时：读 .dah/status.json 直接返回既有结果（幂等重跑不做无用功）。"""
        try:
            info = self.state.resume_plan()
        except Exception:  # noqa: BLE001
            return None
        if not (info.get("status") == "success" or info.get("phase") == "done"):
            return None
        payload = util.read_json(self.workspace / ".dah" / "status.json", None)
        if not isinstance(payload, dict) or not payload:
            return None
        try:
            result = ProjectResult.from_dict(payload)
        except Exception:  # noqa: BLE001
            return None
        self.result = result
        self.result.next_actions = [
            "项目已交付（state=success）：如需重验跑 dah gate；如需重做删除 .dah/state.json 后重跑",
        ]
        self.resume_info = {
            "already_done": True,
            "phase": info.get("phase"),
            "plan_id": info.get("plan_id"),
            "next_action": info.get("next_action"),
        }
        self.reporter("resume: 项目已交付（state=success），直接返回既有结果（不重复执行）")
        return self.resume_info

    # ------------------------------------------------------------------
    # 各阶段
    # ------------------------------------------------------------------
    def _phase_init(self) -> None:
        from . import spec as spec_mod

        self.reporter("init: 写规格确认书 SPEC.md")
        if not self.spec_md:
            self.spec_md = spec_mod.to_markdown(self.spec)
        util.write_text(self.workspace / "SPEC.md", self.spec_md)
        init_result = self.bridge.init(goal=self.spec.goal, title=self.spec.project_key)
        if not init_result.get("ok", False):
            raise RuntimeError(f"project_init 失败: {init_result.get('error') or init_result.get('hint')}")
        self._json_write("init.json", {"ok": True, "degraded": not self.bridge.available, "ts": util.now_iso()})
        self.result.phase = "init"

    def _phase_contract(self) -> dict[str, Any]:
        self.reporter("contract: 冻结架构契约（确定性提取）")
        result = self.bridge.contract(goal_text=self.spec_md, spec_path="SPEC.md")
        if not result.get("ok", False):
            raise RuntimeError(f"project_contract 失败: {result.get('error') or result.get('hint')}")
        contract = contract_from_guard(result)
        if not contract.get("files"):
            # 降级：至少用蓝图/规格里的文件清单
            contract = contract_mod.extract_contract(self.spec_md, self.spec_md)
        self.result.contract_hash = contract.get("contract_hash", "")
        self._json_write("contract.json", contract)
        self._json_write("contract_result.json", result)
        files = contract_mod.expected_files(contract)
        self._add_evidence("contract", "guard.project_contract", f"契约文件 {len(files)} 个", supports=["plan"])
        warnings = list(result.get("warnings") or [])
        if not files:
            warnings.append("契约未提取到文件清单：计划将只依赖蓝图/规格，门禁覆盖会减弱")
        for warning in warnings:
            self.reporter(f"  warning: {warning}")
        self._thought(
            "contract",
            "冻结架构契约",
            f"{len(files)} 个契约文件",
            decision=f"contract_hash={str(self.result.contract_hash)[:16]}",
            data={"files": files[:20]},
        )
        self.result.phase = "contract"
        return contract

    def _phase_plan(self) -> None:
        self.reporter("plan: 契约 → 任务 DAG")
        if self.blueprint is None:
            try:
                parsed = parse_blueprint(self.spec_md)
                problems = validate_blueprint(parsed)
                if parsed.modules and not problems:
                    self.blueprint = parsed
                else:
                    self.reporter(f"  blueprint 不可用（{'; '.join(problems[:3]) or '空蓝图'}），降级 scaffold 模式")
            except Exception as exc:  # noqa: BLE001 - 解析失败按 scaffold 处理
                self.reporter(f"  blueprint 解析失败：{type(exc).__name__}: {exc}，降级 scaffold")
                self.blueprint = None
        plan = planner.plan_project(self.spec, contract=self.contract, blueprint=self.blueprint)
        if self.blueprint is None:
            self.result.next_actions.append(
                "能力边界：当前只对结构化蓝图（crud-cli / data-report）做确定性代码生成；"
                "scaffold 模式只交付契约/计划/门禁/归因，不生成业务代码。"
                "请补充「## 蓝图」JSON 或先把需求澄清成受支持的项目类型。"
            )
        problems = planner.validate_plan(plan, self.contract)
        if problems:
            self.reporter(f"  计划校验问题: {problems[:5]}")
            plan.warnings.extend(problems)
        plan_result = self.bridge.plan(planner.plan_to_guard_tasks(plan))
        if not plan_result.get("ok", False):
            raise RuntimeError(f"project_plan 失败: {plan_result.get('error') or plan_result.get('hint')}")
        self.plan = plan
        self.result.plan_id = plan.plan_id
        self.tasks = {task.task_id: task for task in plan.tasks}
        self._json_write("plan.json", plan.to_dict())
        self._json_write("plan_result.json", plan_result)
        self._add_evidence("plan", "planner.plan_project", f"{len(plan.tasks)} 任务 / {len(plan.layers)} 层", supports=["execute"])
        self._thought(
            "plan",
            "生成任务 DAG",
            f"{len(plan.tasks)} 个任务 / {len(plan.layers)} 层",
            evidence=[f"L{index + 1}: {len(layer)} 个任务" for index, layer in enumerate(plan.layers)],
            decision=f"plan_id={plan.plan_id}",
            data={"tasks": len(plan.tasks), "layers": len(plan.layers)},
        )
        self._recall_lessons()
        self.result.phase = "plan"

    def _phase_execute_and_gate(self, *, completed: set[int] | None = None) -> None:
        assert self.plan is not None
        completed = set(completed or ())
        guard_layers = self._guard_layers()
        if not guard_layers:
            guard_layers = [
                {"layer": index + 1, "tasks": [{"task_id": task_id} for task_id in layer]}
                for index, layer in enumerate(self.plan.layers)
            ]
        registry = None
        runner = TaskRunner(self.workspace, registry=registry, blueprint=self.blueprint, dry_run=False)
        for layer_info in guard_layers:
            seq = int(layer_info.get("layer", 1))
            if seq in completed:
                self.result.gates.append(self._load_gate(seq))
                self.reporter(f"resume: L{seq} 已完成，跳过生成与门禁")
                continue
            layer_task_ids = [item["task_id"] for item in layer_info.get("tasks", [])]
            layer_tasks = [self.tasks[task_id] for task_id in layer_task_ids if task_id in self.tasks]
            self.reporter(f"execute L{seq}: {len(layer_tasks)} 个任务")
            self._thought(
                "execute",
                f"L{seq} 执行生成",
                f"{len(layer_tasks)} 个任务写入工作区",
                evidence=[task.task_id for task in layer_tasks[:10]],
                data={"files": [path for task in layer_tasks for path in task.files][:15]},
            )
            context_digest = self._build_context_digest(seq, layer_tasks)
            for task in layer_tasks:
                tool_result = runner.run(task)
                self._json_write(f"task_{task.task_id}.json", tool_result.to_dict())
                if tool_result.ok:
                    self.result.files_written.extend(tool_result.files_written)
                    if context_digest:
                        task.detail.setdefault("context_digest_chars", len(context_digest))
                else:
                    self._add_evidence("exec", f"task:{task.task_id}", tool_result.stderr[:600])
                    self.reporter(f"  task {task.task_id} 失败（继续跑门禁取证）: {util.clip(tool_result.stderr, 200)}")
            self._run_lesson_probes(seq)
            gate = self._gate_with_repair(seq, runner, layer_tasks)
            self.result.gates.append(gate)
            if gate.status != "passed":
                self.result.status = "failed"
                self.result.next_actions.append(
                    f"修复 L{seq} 门禁失败后重跑：dah run --resume --spec SPEC.md --workspace {self.workspace}"
                )
                self._state(
                    "repair",
                    status="failed",
                    next_action=f"修复 L{seq} 后 dah run --resume --workspace {self.workspace}",
                )
                return
        # 契约符号/交付清单自检（在 guard 之外补强接口漂移检查）
        missing_symbols = contract_mod.check_symbols(self.workspace, self.contract)
        if missing_symbols:
            self.result.status = "failed"
            self.result.next_actions.append(f"契约公开符号缺失: {', '.join(missing_symbols[:10])}")
            self._add_evidence("gate", "contract_symbols", f"缺符号: {missing_symbols[:10]}")
            self._state("repair", status="failed", next_action="补齐契约公开符号后 dah run --resume")
            return
        self.result.status = "success"
        self.result.phase = "gate"
        self._state("gate", status="running")

    def _load_gate(self, seq: int) -> GateSummary:
        """续传时恢复已完成里程碑的门禁摘要（优先读落盘 gate_L*.json）。"""
        payload = util.read_json(self.workspace / ".dah" / f"gate_L{seq}.json", None)
        if isinstance(payload, dict) and payload:
            try:
                return GateSummary.from_dict(payload)
            except Exception:  # noqa: BLE001
                pass
        return GateSummary(kind="milestone", status="passed", milestone_seq=seq, detail="resume: 已完成（从 state 恢复）")


    def _gate_with_repair(self, seq: int, runner: TaskRunner, layer_tasks: list[TaskCard]) -> GateSummary:
        raw_gate = self.bridge.gate("milestone", seq)
        self._json_write(f"gate_L{seq}_raw.json", raw_gate)
        gate = summarize_gate(raw_gate, kind="milestone")
        self._json_write(f"gate_L{seq}.json", gate.to_dict())
        self._record_gate_state(gate)
        self._reason_about_gate(seq, raw_gate)
        self._impact_after_failure(seq, gate)
        self._add_evidence(
            "gate",
            f"guard.milestone.L{seq}",
            f"status={gate.status}; failed={gate.failed_checks}; attribution={gate.attribution_category}",
            supports=["repair"] if gate.status != "passed" else ["delivery"],
        )
        error_text = util.clip(
            "\n".join(
                [
                    str(gate.detail or ""),
                    " ".join(str(item) for item in (gate.failed_checks or [])),
                    str(raw_gate.get("reason") or ""),
                ]
            ),
            6000,
        )
        self._thought(
            "gate",
            f"L{seq} 里程碑门禁",
            f"status={gate.status}; failed={gate.failed_checks}; attribution={gate.attribution_category}",
            evidence=list(gate.failed_checks or [])[:8],
            decision="通过" if gate.status == "passed" else "进入归因修复",
        )
        attempt = 0
        last_diagnosis = None
        last_actions: list[str] = []
        self._repair_files.clear()
        while gate.status != "passed" and attempt < self.max_repairs:
            attempt += 1
            diagnosis = diagnose_gate(self._gate_report_for_diagnosis(raw_gate, seq))
            last_diagnosis = diagnosis
            actions = repair_actions(diagnosis, attempt=attempt)
            last_actions = [str(item) for item in actions]
            self.reporter(f"repair L{seq} #{attempt}: {diagnosis.category} -> {actions[:3]}")
            self._json_write(f"diagnosis_L{seq}_{attempt}.json", diagnosis.to_dict())
            self._add_experience_from_failure(diagnosis, seq, attempt)
            self._thought(
                "diagnose",
                f"L{seq} 失败归因 #{attempt}",
                f"category={diagnosis.category}; confidence={getattr(diagnosis, 'confidence', '')}",
                evidence=[str(item)[:200] for item in (getattr(diagnosis, "evidence", []) or [])][:6],
                decision="修复动作: " + "; ".join(str(item) for item in actions[:3]),
            )
            applied = self._apply_repairs(runner, diagnosis, layer_tasks)
            self.result.repairs += 1
            if not applied:
                self.reporter("  没有可执行的确定性修复动作，停止重试（不伪造完成）")
                self._thought("repair", f"L{seq} 修复 #{attempt}", "没有可执行的确定性修复动作", decision="停止重试（不伪造完成）")
                break
            raw_gate = self.bridge.gate("milestone", seq)
            self._json_write(f"gate_L{seq}_retry{attempt}_raw.json", raw_gate)
            gate = summarize_gate(raw_gate, kind="milestone")
            self._json_write(f"gate_L{seq}_retry{attempt}.json", gate.to_dict())
            self._thought(
                "repair",
                f"L{seq} 修复后复验 #{attempt}",
                f"status={gate.status}; failed={gate.failed_checks}",
                decision="修复成功" if gate.status == "passed" else "继续归因",
            )
            self._add_evidence(
                "gate",
                f"guard.milestone.L{seq}.retry{attempt}",
                f"status={gate.status}; failed={gate.failed_checks}",
            )
        if gate.status == "passed" and attempt > 0 and last_diagnosis is not None:
            self._record_repair_lesson(
                seq=seq,
                diagnosis=last_diagnosis,
                gate=gate,
                error_text=error_text,
                fix_actions=last_actions,
            )
        self._thought(
            "gate",
            f"L{seq} 门禁终态",
            f"status={gate.status}（尝试修复 {attempt} 次）",
            decision="L{} 通过".format(seq) if gate.status == "passed" else "L{} 失败，需人工处理".format(seq),
        )
        return gate

    def _gate_report_for_diagnosis(self, raw_gate: dict[str, Any], seq: int) -> dict[str, Any]:
        """优先读取 guard 落盘的完整 report.json（含 checks/attribution），否则用门禁返回。"""
        report_path = str(raw_gate.get("report_path") or "")
        if report_path:
            full = util.read_json(report_path, None)
            if isinstance(full, dict) and full:
                return full
        log_dir = str(raw_gate.get("log_dir") or "")
        if log_dir and Path(log_dir).is_dir():
            stderr_blob: list[str] = []
            for log_file in sorted(Path(log_dir).glob("*.log"))[:4]:
                stderr_blob.append(util.read_text(log_file)[-4000:])
            if stderr_blob:
                merged = dict(raw_gate)
                merged["reason"] = (str(merged.get("reason") or "") + "\n" + "\n".join(stderr_blob))[:8000]
                return merged
        return raw_gate

    def _record_gate_state(self, gate: GateSummary) -> None:
        """把里程碑结果写入状态机（断点续传的唯一事实来源）。"""
        try:
            status = "passed" if gate.status == "passed" else "failed"
            self.state.record_milestone(
                int(gate.milestone_seq or 0),
                status,
                kind=gate.kind,
                failed_checks=gate.failed_checks,
                attribution_category=gate.attribution_category,
                report_path=gate.report_path,
                detail=gate.detail,
            )
        except Exception:  # noqa: BLE001 - 状态是旁路审计
            pass

    def _reason_about_gate(self, seq: int, raw_gate: dict[str, Any]) -> None:
        """门禁失败时跑确定性推理（证据图+规则+溯因+最小诊断集+探针），落盘供审计。"""
        if str(raw_gate.get("status") or "") == "passed":
            return
        try:
            from .reason import analyze_gate

            report = self._gate_report_for_diagnosis(raw_gate, seq)
            reasoning = analyze_gate(report)
            self._json_write(f"reason_L{seq}.json", reasoning.to_dict())
        except Exception as exc:  # noqa: BLE001 - 推理层不可用不阻塞归因修复
            self.reporter(f"  reason 深度归因不可用（降级）: {type(exc).__name__}: {exc}")

    def _impact_after_failure(self, seq: int, gate: GateSummary) -> None:
        """门禁失败后算 AST 影响面（改动安全网），只记录不自动改代码。"""
        changed = [path for path in (gate.attribution_files or []) if path]
        try:
            from .bigproject.impact import impact

            report = impact(self.workspace, changed)
            payload = report.to_dict() if hasattr(report, "to_dict") else dict(report)
            payload.setdefault("changed", changed)
            self._json_write(f"impact_L{seq}.json", payload)
            affected = payload.get("affected_files") or []
            if affected:
                self.result.next_actions.append(
                    f"L{seq} 影响面: {len(affected)} 个文件受影响（.dah/impact_L{seq}.json）"
                )
                self._add_evidence("gate", f"impact.L{seq}", f"affected={affected[:8]}", supports=["repair"])
        except Exception as exc:  # noqa: BLE001 - 影响面不可用不阻塞修复
            self.reporter(f"  影响面分析不可用（降级）: {type(exc).__name__}: {exc}")

    def _apply_repairs(self, runner: TaskRunner, diagnosis, layer_tasks: list[TaskCard]) -> bool:
        """把归因转成确定性任务（重生成文件/补写文件）；返回是否有动作被执行。"""
        applied = False
        category = getattr(diagnosis, "category", "unknown")
        target_files: list[str] = []
        for candidate in getattr(diagnosis, "candidates", [])[:3]:
            location = str(candidate.get("location") or "")
            if location:
                path = location.split(":")[0].strip()
                if path and (self.workspace / path).exists() or path.endswith(".py"):
                    target_files.append(path)
        # 也在层任务声明的文件里找（归因可能只给了模块名）
        if not target_files:
            for task in layer_tasks:
                if task.kind in ("write_source", "write_test", "write_entry") and task.files:
                    target_files.extend(task.files[:1])
        target_files = [item for item in dict.fromkeys(target_files) if item]
        for path in target_files[:2]:
            task = None
            for candidate_task in layer_tasks:
                if path in candidate_task.files and candidate_task.kind in ("write_source", "write_test", "write_doc", "write_entry"):
                    task = candidate_task
                    break
            if task is None:
                task = TaskCard(
                    task_id=f"fix_{util.stable_hash(path, category, 'fix')[:8]}",
                    title=f"修复 {category}: 重写 {path}",
                    kind="write_source",
                    files=[path],
                    detail={"repair": True, "category": category},
                )
            # 只对"可重生成"的文件动手；未知文件不猜内容
            role = (self.blueprint.modules.get(path, "") if self.blueprint else "")
            if not role and not path.endswith(".py"):
                continue
            result = runner.run(task)
            applied = applied or result.ok
            if result.ok and task.files:
                self._repair_files.update(str(path) for path in task.files)
            self._json_write(f"repair_{task.task_id}.json", result.to_dict())
        return applied

    def _phase_cleanroom(self) -> None:
        self.reporter("cleanroom: 一次性干净环境终验（会创建 venv，较慢）")
        gate = summarize_gate(self.bridge.gate("cleanroom"), kind="cleanroom")
        self.result.gates.append(gate)
        self._json_write("gate_cleanroom.json", gate.to_dict())
        self._add_evidence(
            "gate",
            "guard.cleanroom",
            f"status={gate.status}; failed={gate.failed_checks}",
            supports=["delivery"],
        )
        self._thought(
            "cleanroom",
            "cleanroom 干净环境终验",
            f"status={gate.status}; failed={gate.failed_checks}",
            evidence=list(gate.failed_checks or [])[:8],
            decision="干净环境可交付" if gate.status == "passed" else "干净环境不通过",
        )
        if gate.status != "passed":
            self.result.status = "failed"
            self.result.next_actions.append("cleanroom 未通过：修复依赖/入口/测试后重跑 cleanroom 门禁")

    # ------------------------------------------------------------------
    # 上下文 / 经验 / 终态
    # ------------------------------------------------------------------
    def _context_setup(self) -> None:
        if not self.use_context:
            return
        try:
            from .context import ContextStore, extract_facts, pack

            db_path = self.workspace / ".dah" / "context.db"
            self._context_store = ContextStore(db_path)
            facts = extract_facts(self.spec_md, turn=0, source="spec") if self.spec_md else []
            self._context_store.add_facts(facts)
            self._context_pack = pack
        except Exception as exc:  # noqa: BLE001 - 上下文层不可用不阻塞交付
            self.reporter(f"  上下文层不可用（降级继续）: {type(exc).__name__}: {exc}")
            self._context_store = None

    def _build_context_digest(self, seq: int, layer_tasks: list[TaskCard]) -> str:
        if self._context_store is None or not getattr(self, "_context_pack", None):
            return ""
        try:
            queries = [f"L{seq}"] + [path for task in layer_tasks for path in task.files[:3]]
            packed = self._context_pack(self._context_store, queries, budget_chars=1500)
            if packed.text:
                util.write_text(self.workspace / ".dah" / "context" / f"L{seq}.md", packed.text)
            return packed.text
        except Exception:  # noqa: BLE001
            return ""

    def _add_experience_from_failure(self, diagnosis, seq: int, attempt: int) -> None:
        try:
            store = self._experience_store()
            from .schemas import ExperienceEntry

            store.add(
                ExperienceEntry(
                    level="L1",
                    task_type="build_project",
                    env_tags=["python", "guard", "deterministic"],
                    strategy=f"L{seq} 门禁失败归因 {diagnosis.category}，尝试修复动作 {getattr(diagnosis, 'suggested_actions', [])[:2]}",
                    conditions=f"attempt={attempt}",
                    failure_prevention=str(diagnosis.detail or diagnosis.category),
                    source_trajectory_ids=[self.result.project_key],
                )
            )
        except Exception:  # noqa: BLE001
            pass

    def _experience_store(self) -> ExperienceStore:
        if self._experience is None:
            self._experience = ExperienceStore(paths.EXP_DB)
        return self._experience

    def _finalize(self) -> None:
        # 1) L0 轨迹
        trajectory = Trajectory(
            task_type="build_project",
            goal=self.spec.goal,
            project_key=self.result.project_key,
            phases=[
                {"phase": "contract", "ok": bool(self.contract), "hash": self.result.contract_hash},
                {"phase": "plan", "ok": self.plan is not None, "plan_id": self.result.plan_id},
                {"phase": "gates", "ok": self.result.status == "success", "count": len(self.result.gates)},
            ],
            result="success" if self.result.status == "success" else "failed",
            gate_reports=[gate.to_dict() for gate in self.result.gates],
            duration_ms=self.result.duration_ms,
        )
        self.result.traj_id = trajectory.traj_id
        try:
            store = self._experience_store()
            store.record_trajectory(trajectory)
            store.reflect(trajectory)
        except Exception:  # noqa: BLE001
            pass
        # 2) 证据 / 报告
        self.result.evidence_ids = [item.evidence_id for item in self._evidence]
        for debt in self._collect_debts():
            self.result.open_debts.append(debt)
        try:
            report = delivery_report(
                self.result,
                spec=self.spec,
                evidence=self._evidence,
                directives=None,
            )
        except Exception as exc:  # noqa: BLE001
            report = f"# 交付报告\n\n- 状态: {self.result.status}\n- 阶段: {self.result.phase}\n- 组装层异常: {exc}\n"
        util.write_text(self.workspace / ".dah" / "REPORT.md", report)
        self._json_write("status.json", self.result.to_dict())
        self._thought(
            "final",
            "交付终态",
            f"status={self.result.status}; phase={self.result.phase}; gates={len(self.result.gates)}; "
            f"repairs={self.result.repairs}",
            evidence=[f"{gate.kind}.L{gate.milestone_seq}={gate.status}" for gate in self.result.gates],
            decision=str(self.result.next_actions[0])[:300] if self.result.next_actions else "已交付",
            data={
                "files_written": len(self.result.files_written),
                "duration_ms": self.result.duration_ms,
                "lessons_recalled": len(self._lesson_hits),
            },
        )
        self._thoughts_flush()
        # 3) 状态机终态 + 文件哈希基线（供下次 --resume 检测漂移）
        try:
            if self.result.status == "success":
                self.state.transition("done", status="success", next_action="已交付：可 cleanroom 终验/交付")
            else:
                action = self.result.next_actions[0] if self.result.next_actions else "查看 .dah/REPORT.md"
                self.state.transition("failed", status="failed", next_action=action)
            self.state.snapshot_files()
        except Exception:  # noqa: BLE001 - 状态旁路，不阻塞交付报告
            pass

    def _collect_debts(self) -> list[dict[str, Any]]:
        try:
            state = self.bridge.state()
            return list(state.get("debts") or [])[:20]
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _guard_layers(self) -> list[dict[str, Any]]:
        raw = util.read_json(self.workspace / ".dah" / "plan_result.json", {}) or {}
        layers = raw.get("layers")
        if isinstance(layers, list) and layers and isinstance(layers[0], dict):
            return layers
        return []

    def _json_write(self, name: str, payload: dict[str, Any]) -> None:
        util.write_json(self.workspace / ".dah" / name, payload)

    def _add_evidence(
        self,
        kind: str,
        source: str,
        content: str,
        *,
        supports: list[str] | None = None,
        contradicts: list[str] | None = None,
    ) -> Evidence:
        evidence = Evidence(
            kind=kind,
            source=source,
            content=content,
            supports=supports or [],
            contradicts=contradicts or [],
        )
        self._evidence.append(evidence)
        return evidence


def run_project(
    workspace: str | Path,
    spec: SpecDoc,
    *,
    blueprint: Blueprint | None = None,
    cleanroom: bool = False,
    max_repairs: int = 2,
    reporter=None,
    resume: bool = False,
) -> ProjectResult:
    """便捷入口：单次跑完一个项目的全部阶段（resume=True 时从上次断点继续）。"""
    driver = ProjectDriver(
        workspace,
        spec,
        blueprint=blueprint,
        cleanroom=cleanroom,
        max_repairs=max_repairs,
        reporter=reporter,
        resume=resume,
    )
    return driver.run()


def capability_catalog() -> dict[str, Any]:
    """能力边界（诚实声明）：系统能确定性交付什么、不能交付什么。"""
    return {
        "can_deliver": [
            "structured-spec 的 Python 多文件 CLI 项目（crud-cli：json/csv 存储、增删改查/搜索/汇总）",
            "data-report 类 Python CLI（CSV 分组聚合/排序/格式化输出）",
            "http-json-api 类 Python 项目（标准库 http.server + sqlite3 JSON API：models/store/service/api/main + tests，"
            "参数化 SQL/事务/唯一约束，400/404/405/409/500；`python main.py --selftest` 用 urllib 真打随机端口自检，"
            "pytest 含真实 HTTP 集成测试；并自带美化 Web 管理页 web/index.html + styles.css + app.js，"
            "设计 tokens 优先取 dah.bridge.design、缺失内置 fallback，fetch+textContent 防 XSS、响应式/空状态/"
            "错误提示/reduced-motion，api.py 增加 / 与 /static/* 静态路由）",
            "上述项目的 tests/README/run.bat/入口，且通过 guard 里程碑 + cleanroom 门禁",
            "任意项目的契约/计划/门禁/归因/债务/影响面（scaffold 模式，不保证代码逻辑）",
            "大项目工程能力：断点续传（state 状态机 + 漂移检测）、AST 影响面、规模规划/里程碑切分、"
            "合成大项目压测（12 模块 77 文件/77 任务）、跨文件确定性重命名（dah big ...）",
            "确定性推理：失败归因/最小诊断集/下一步探针、规格评审、FMEA 风险登记、多准则决策敏感度（dah reason ...）",
            "可输出的思考过程：dah think 把推理/决策步骤逐条展开（数值来自真实结果字段），"
            "dah run 把每个决策写进 .dah/thoughts.jsonl，dah trace 可回放（不是 LLM 生发文本）",
            "反思经验闭环：门禁失败→修复成功后沉淀结构化 Lesson（错误签名/根因/实际修复动作/验证），"
            "同类失败自动转为下次项目的确定性检查项（probe），dah lesson 可查/治理（dah reflection）",
            "设计系统建议：直读 DSH 插件 dsh-ui-ux-pro-max 的离线数据（88 风格/192 配色/74 字体对/119 UX 规则），"
            "输出调色板/字体/版式/CSS 变量（dah design，纯本地、无 LLM）",
            "视觉 QA：本机截图 + 本地多模态模型理解（layout/对比度/遮挡/可读性），无 VLM 时显式失败不伪造（dah visual）",
            "本地能力复用：RAG 检索（rag_search/rag_agent）、联网检索研究（research）、计算机能力（pc_*）",
        ],
        "cannot_deliver": [
            "未结构化/无契约的任意业务系统（需先澄清成 SPEC.md）",
            "需要训练模型/外部服务/复杂 GUI/非 Python 技术栈的项目（v0 不生成，会明确失败而不是伪造）",
            "需要发明新算法的逻辑（确定性生成器只组合已验证模式）",
            "跨会话/跨机器的经验学习（经验库只在本机 SQLite；不做在线训练）",
            "云端视觉/美学判断：视觉理解只走本机多模态端点，没模型就明确失败；不做『设计已评审通过』的伪结论",
            "DSH 里未暴露为 MCP server 的插件工具：DAH 只能直读其离线数据或由 DSH 模型编排；"
            "已接 MCP 的 sidecar（slm/guard/pc）可被 DAH 直接调用",
        ],
        "reasoning": {
            "engine": "dah.reason（证据图 + 规则前向链 + 溯因 log-odds + 最小诊断集 + EIG 探针 + 决策敏感度）",
            "modes": ["failure", "spec", "risk", "decision"],
            "thought_stream": "dah think / MCP think（步骤 + 数值来源字段）/ .dah/thoughts.jsonl / dah trace",
            "boundary": "只做证据可达的推理；证据不足返回 unknown/低置信度，不编造结论",
        },
        "reflection": {
            "engine": "dah.reflection（失败证据 → 归一化签名 → Lesson → 确定性 probe）",
            "store": "data/lessons.db（本机 SQLite；signature 去重 + hits 复用计数 + 生命周期治理）",
            "boundary": "只记录真实证据与实际修复动作；不做在线训练；probe 只做只读 regex 检查",
        },
        "bridges": {
            "protocol": "MCP stdio（DAH 作 client 调本地 sidecar）",
            "servers": ["slm（RAG/联网/codebank）", "guard（项目门禁）", "pc（屏幕/窗口/键鼠/视觉）"],
            "design_data": "直读 DSH 插件 dsh-ui-ux-pro-max 离线 index.json（MIT；env DAH_DESIGN_DATA 可覆盖）",
            "boundary": "sidecar/视觉模型不可用时工具返回 ok=False+hint；绝不伪造检索/截图/视觉结论",
        },
        "mcp_server": {
            "entry": "python -m dah.mcp_server",
            "dsh_tool_prefix": "mcp__dah__*",
            "tools": 23,
            "install": "python scripts/install_mcp.py --install（改 DSH profile，重启 DSH 生效）",
        },
        "pattern_catalog": catalog(),
    }
