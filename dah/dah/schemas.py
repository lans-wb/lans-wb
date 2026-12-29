"""全系统共享的数据契约（dataclass）。

约定：
- 所有模块之间只通过本文件定义的结构 + 普通 dict/list 传递数据；
- 每个类型都有 `to_dict()`；`from_dict()` 用于从 JSON 恢复（宽松，缺字段用默认值）；
- 本文件 OWNED BY Lead：任何字段变更必须先通知 Lead，其它模块不得私自改。

设计参考：用户给的《非LLM确定性Agent系统建设清单》§2 核心数据结构，
但按工程可执行性做了收敛（例如 evidence 用统一 Evidence 而不是按类型分散）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Literal

from .util import now_iso, short_id

# ---------------------------------------------------------------------------
# 常量（模块间共享枚举；新增值必须同步测试）
# ---------------------------------------------------------------------------
INTENT_TYPES = (
    "build_project",  # 从需求交付一个可运行项目
    "modify_code",  # 修改/扩展已有代码
    "debug",  # 定位并修复失败
    "explain",  # 解释代码/方案
    "qa",  # 问答
    "plan",  # 只要计划/设计
    "analyze",  # 数据分析/统计
    "unknown",
)

#: 澄清维度：目的/硬约束/成功标准/范围/输入输出/环境
DIMENSIONS = ("purpose", "constraints", "success", "scope", "io", "environment")

#: 任务种类（runner 按 kind 分派确定性执行策略）
TASK_KINDS = (
    "write_source",  # 生成源码模块
    "write_test",  # 生成测试
    "write_doc",  # 生成 README/文档
    "write_entry",  # 生成入口/启动脚本
    "verify",  # 运行验证
    "fix",  # 按归因修复
    "custom",  # 外部注册的确定性配方
)

#: 上下文事实种类
FACT_KINDS = ("decision", "param", "constraint", "path", "number", "open", "fact", "evidence")

#: 打包优先级：0 永不丢，3 可丢
PRIORITY_HINTS = {0: "must_keep", 1: "high", 2: "normal", 3: "low"}

#: 项目驱动阶段
PROJECT_PHASES = ("init", "contract", "plan", "execute", "gate", "repair", "cleanroom", "done", "failed")


def _payload(obj: Any) -> dict[str, Any]:
    return asdict(obj)


class _DictMixin:
    def to_dict(self) -> dict[str, Any]:
        return _payload(self)  # type: ignore[arg-type]

    @classmethod
    def from_dict(cls, data: Any):  # type: ignore[override]
        if not isinstance(data, dict):
            return cls()
        allowed = {item.name for item in fields(cls)}  # type: ignore[arg-type]
        return cls(**{key: value for key, value in data.items() if key in allowed})  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# ① 意图门控
# ---------------------------------------------------------------------------
@dataclass
class IntentResult(_DictMixin):
    """意图门控输出：够不够明确 + 缺哪些澄清维度。"""

    clear: bool = False
    intent_type: str = "unknown"
    confidence: float = 0.0
    signals: list[str] = field(default_factory=list)  # 命中的规则证据
    missing: list[str] = field(default_factory=list)  # DIMENSIONS 子集
    questions: list[str] = field(default_factory=list)  # 建议询问的问题
    normalized_goal: str = ""
    language: str = "zh"
    elapsed_ms: int = 0


# ---------------------------------------------------------------------------
# ② 澄清 + 规格确认书
# ---------------------------------------------------------------------------
@dataclass
class ClarificationQuestion(_DictMixin):
    """澄清问题模板实例（VoI 打分决定提问顺序）。"""

    qid: str = ""
    dimension: str = "purpose"
    question: str = ""
    why: str = ""
    voi: float = 0.0  # 0..1 价值/成本比
    options: list[str] = field(default_factory=list)
    default: str = ""
    required: bool = True


@dataclass
class SpecDoc(_DictMixin):
    """规格确认书（冻结后可执行约束；后续所有阶段只引用它）。"""

    spec_id: str = field(default_factory=lambda: short_id("spec", 8))
    project_key: str = ""
    goal: str = ""
    expected_result: str = ""
    hard_constraints: list[str] = field(default_factory=list)
    success_criteria: list[str] = field(default_factory=list)
    scope_in: list[str] = field(default_factory=list)
    scope_out: list[str] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    answers: dict[str, str] = field(default_factory=dict)
    blueprint: dict[str, Any] | None = None
    status: Literal["draft", "confirmed", "frozen"] = "draft"
    version: int = 1
    source: str = "auto"  # auto / user / template
    created_at: str = field(default_factory=now_iso)


# ---------------------------------------------------------------------------
# 项目蓝图（确定性代码生成的输入；由 patterns.parse_blueprint 从需求文本解析）
# ---------------------------------------------------------------------------
@dataclass
class FieldSpec(_DictMixin):
    name: str = "id"
    type: str = "str"  # str | int | float | bool
    required: bool = True
    default: str | None = None
    description: str = ""


@dataclass
class EntitySpec(_DictMixin):
    name: str = "Item"  # 类名，如 Expense
    table: str = "items"
    fields: list[FieldSpec] = field(default_factory=list)
    id_field: str = "id"


@dataclass
class OperationSpec(_DictMixin):
    """一个业务操作（映射到 CLI 子命令 + 存储操作 + 可选汇总）。"""

    name: str = "add"  # add/list/get/update/delete/search/sum/import/export
    command: str = ""  # CLI 子命令名，缺省同 name
    args: list[str] = field(default_factory=list)  # 位置参数（对应实体字段）
    opts: list[str] = field(default_factory=list)  # 选项参数
    field: str = ""  # 聚合目标字段（sum 用）
    group_by: str = ""  # 分组字段（sum/report 用）
    description: str = ""


@dataclass
class CLISpec(_DictMixin):
    prog: str = "app"
    entry: str = "main.py"
    commands: list[str] = field(default_factory=list)
    selftest: bool = True


@dataclass
class Blueprint(_DictMixin):
    """项目蓝图：声明式描述“要交付什么”，由确定性生成器编译成文件。"""

    name: str = "app"
    kind: str = "crud-cli"  # crud-cli | data-report | scaffold
    storage: str = "json"  # json | csv | sqlite | none
    entity: EntitySpec = field(default_factory=EntitySpec)
    operations: list[OperationSpec] = field(default_factory=list)
    cli: CLISpec = field(default_factory=CLISpec)
    modules: dict[str, str] = field(default_factory=dict)  # 文件路径 -> 角色
    interfaces: list[str] = field(default_factory=list)  # 公开接口签名行（含 `# file.py` 归属标记）
    dependencies: list[str] = field(default_factory=list)
    quality: list[str] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    data_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# ③ 计划
# ---------------------------------------------------------------------------
@dataclass
class TaskCard(_DictMixin):
    """可执行任务卡：一个任务 = 一批文件 + 验收条件 + 生成参数。"""

    task_id: str = field(default_factory=lambda: short_id("task", 8))
    title: str = ""
    kind: str = "write_source"
    files: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    layer: int = 0
    status: str = "pending"


@dataclass
class Plan(_DictMixin):
    plan_id: str = field(default_factory=lambda: short_id("plan", 8))
    project_key: str = ""
    tasks: list[TaskCard] = field(default_factory=list)
    layers: list[list[str]] = field(default_factory=list)
    contract_hash: str = ""
    generated_at: str = field(default_factory=now_iso)
    warnings: list[str] = field(default_factory=list)
    mode: str = "blueprint"  # blueprint | scaffold


# ---------------------------------------------------------------------------
# ④ 工具执行 / 证据
# ---------------------------------------------------------------------------
@dataclass
class ToolResult(_DictMixin):
    tool: str = ""
    ok: bool = False
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    files_written: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    evidence_id: str = ""


@dataclass
class Evidence(_DictMixin):
    evidence_id: str = field(default_factory=lambda: short_id("ev", 8))
    kind: str = "exec"  # exec | file | test | gate | history | pattern | user
    source: str = ""
    content: str = ""
    confidence: float = 1.0
    supports: list[str] = field(default_factory=list)
    contradicts: list[str] = field(default_factory=list)
    ts: str = field(default_factory=now_iso)


@dataclass
class Diagnosis(_DictMixin):
    category: str = "unknown"
    candidates: list[dict[str, Any]] = field(default_factory=list)
    evidence_chain: list[str] = field(default_factory=list)
    pending_checks: list[str] = field(default_factory=list)
    suggested_actions: list[str] = field(default_factory=list)
    detail: str = ""
    confidence: float = 0.0


# ---------------------------------------------------------------------------
# ⑤ 上下文 / 经验
# ---------------------------------------------------------------------------
@dataclass
class ContextFact(_DictMixin):
    fact_id: str = field(default_factory=lambda: short_id("fact", 8))
    kind: str = "fact"
    key: str = ""
    value: str = ""
    text: str = ""
    turn: int = 0
    priority: int = 2  # 0..3
    source: str = "user"
    active: bool = True
    ts: str = field(default_factory=now_iso)


@dataclass
class PackResult(_DictMixin):
    text: str = ""
    facts_included: list[str] = field(default_factory=list)
    facts_dropped: list[str] = field(default_factory=list)
    chars: int = 0
    token_estimate: int = 0
    budget_chars: int = 0
    sections: list[str] = field(default_factory=list)


@dataclass
class Trajectory(_DictMixin):
    traj_id: str = field(default_factory=lambda: short_id("traj", 8))
    task_type: str = "build_project"
    goal: str = ""
    project_key: str = ""
    phases: list[dict[str, Any]] = field(default_factory=list)
    result: str = "unknown"  # success | failed | partial
    gate_reports: list[dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    ts: str = field(default_factory=now_iso)


@dataclass
class ExperienceEntry(_DictMixin):
    exp_id: str = field(default_factory=lambda: short_id("exp", 8))
    level: str = "L1"  # L1 单任务反思 | L2 跨任务规律
    task_type: str = ""
    env_tags: list[str] = field(default_factory=list)
    strategy: str = ""
    conditions: str = ""
    failure_prevention: str = ""
    source_trajectory_ids: list[str] = field(default_factory=list)
    success_count: int = 0
    fail_count: int = 0
    status: str = "active"  # active | deprecated
    ts: str = field(default_factory=now_iso)

    @property
    def score(self) -> float:
        total = self.success_count + self.fail_count
        return 0.0 if total == 0 else self.success_count / total


# ---------------------------------------------------------------------------
# ⑥ 项目交付结果
# ---------------------------------------------------------------------------
@dataclass
class GateSummary(_DictMixin):
    kind: str = "milestone"
    status: str = "unknown"
    milestone_seq: int | None = None
    failed_checks: list[str] = field(default_factory=list)
    attribution_category: str = ""
    attribution_files: list[str] = field(default_factory=list)
    attribution_modules: list[str] = field(default_factory=list)
    detail: str = ""
    duration_ms: int = 0
    run_id: str = ""
    report_path: str = ""


@dataclass
class ProjectResult(_DictMixin):
    project_key: str = ""
    workspace: str = ""
    phase: str = "init"
    status: str = "unknown"  # success | failed | partial
    contract_hash: str = ""
    plan_id: str = ""
    files_written: list[str] = field(default_factory=list)
    gates: list[GateSummary] = field(default_factory=list)
    repairs: int = 0
    duration_ms: int = 0
    evidence_ids: list[str] = field(default_factory=list)
    open_debts: list[dict[str, Any]] = field(default_factory=list)
    next_actions: list[str] = field(default_factory=list)
    traj_id: str = ""


# ---------------------------------------------------------------------------
# ⑦ 组装 / 评估
# ---------------------------------------------------------------------------
@dataclass
class AssemblyDirective(_DictMixin):
    """输出组装指令：只允许依据证据组装，不允许推理/生成新事实。"""

    kind: str = "delivery_report"  # delivery_report | diagnosis | clarification | qa
    tone: str = "简洁"
    must_include: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    max_chars: int = 4000


@dataclass
class BenchMetric(_DictMixin):
    name: str = ""
    value: float = 0.0
    unit: str = ""
    target: float | None = None
    ok: bool = True
    detail: str = ""


# ---------------------------------------------------------------------------
# ⑧ 推理 / 决策 / 研究 / 桥接 / 大项目（v0.2 新增）
# ---------------------------------------------------------------------------
#: 推理模式（reason 包按 mode 分派确定性分析器）
REASON_MODES = ("auto", "failure", "decision", "spec", "risk", "impact")


@dataclass
class ReasoningResult(_DictMixin):
    """确定性推理结果：假设排序 + 最小诊断集 + 证据链 + 待验证 + 下一步探针。

    约定：`text` 只能由证据/假设/规则槽位组装（assemble 层），不得引入新事实。
    """

    question: str = ""
    mode: str = "auto"
    category: str = "unknown"
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    conclusions: list[dict[str, Any]] = field(default_factory=list)
    minimal_diagnoses: list[list[str]] = field(default_factory=list)
    evidence_chain: list[str] = field(default_factory=list)
    contradictions: list[str] = field(default_factory=list)
    pending_checks: list[str] = field(default_factory=list)
    next_probe: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    rules_fired: list[str] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    elapsed_ms: int = 0
    text: str = ""


@dataclass
class DecisionResult(_DictMixin):
    """多准则决策：权重显式、归一化、支配检测、敏感度（哪个权重变化会翻盘）。"""

    decision: str = ""
    criteria: list[dict[str, Any]] = field(default_factory=list)
    options: list[dict[str, Any]] = field(default_factory=list)
    winner: str = ""
    robust: bool = False
    sensitivity: list[dict[str, Any]] = field(default_factory=list)
    rationale: list[str] = field(default_factory=list)


@dataclass
class ResearchResult(_DictMixin):
    """联网/本地 RAG 研究结果：来源分级 + 跨源一致 + 缺口（不生成事实）。"""

    question: str = ""
    queries: list[str] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    used_rag: bool = False
    cache_hits: int = 0
    ok: bool = True
    error: str = ""
    elapsed_ms: int = 0
    text: str = ""


@dataclass
class BridgeStatus(_DictMixin):
    """本地 MCP sidecar 桥接状态（slm / guard / pc）。"""

    server: str = ""
    available: bool = False
    running: bool = False
    tools: int = 0
    detail: str = ""
    last_error: str = ""


@dataclass
class ProjectState(_DictMixin):
    """大项目持久状态机（.dah/state.json）：断点续传 + 漂移检测。"""

    project_key: str = ""
    workspace: str = ""
    phase: str = "init"
    status: str = "pending"  # pending | running | success | failed | partial
    spec_hash: str = ""
    contract_hash: str = ""
    plan_id: str = ""
    milestones: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    attempts: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    next_action: str = ""
    updated_at: str = field(default_factory=now_iso)
    ts: str = field(default_factory=now_iso)


@dataclass
class ImpactReport(_DictMixin):
    """AST 影响面：改一个文件会波及哪些文件/符号/测试/入口。"""

    changed: list[str] = field(default_factory=list)
    affected_files: list[str] = field(default_factory=list)
    affected_symbols: list[dict[str, Any]] = field(default_factory=list)
    affected_tests: list[str] = field(default_factory=list)
    entry_reachable: bool = True
    cycles: list[list[str]] = field(default_factory=list)
    suggested_tasks: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    elapsed_ms: int = 0


__all__ = [
    "INTENT_TYPES",
    "DIMENSIONS",
    "TASK_KINDS",
    "FACT_KINDS",
    "PRIORITY_HINTS",
    "PROJECT_PHASES",
    "REASON_MODES",
    "IntentResult",
    "ClarificationQuestion",
    "SpecDoc",
    "FieldSpec",
    "EntitySpec",
    "OperationSpec",
    "CLISpec",
    "Blueprint",
    "TaskCard",
    "Plan",
    "ToolResult",
    "Evidence",
    "Diagnosis",
    "ContextFact",
    "PackResult",
    "Trajectory",
    "ExperienceEntry",
    "GateSummary",
    "ProjectResult",
    "AssemblyDirective",
    "BenchMetric",
    "ReasoningResult",
    "DecisionResult",
    "ResearchResult",
    "BridgeStatus",
    "ProjectState",
    "ImpactReport",
]
