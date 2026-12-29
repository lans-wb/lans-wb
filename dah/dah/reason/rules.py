"""确定性前向链规则引擎：pattern 子集匹配 + $变量绑定 + fixpoint 推理 + provenance。

OWNED BY teammate: knowledge（reason 包）。核心约定：

1. **pattern 子集匹配**：一条规则的多条正则必须**全部**在同一段观测文本里命中
   （不是整段完全匹配，而是「子集命中」）；所有命名分组合并成绑定变量。任一正则
   未命中 → 该规则不触发。
2. **$变量绑定**：规则的 `hypothesis`/`probe` 模板用 `$变量名` 引用绑定；变量缺失时
   退回 `hypothesis_plain`（可审计，不硬拼）。
3. **前向链**：带 `requires` 的规则要求若干已派生事实同时存在；变量同名且值相同的
   事实才能组合（`same_vars`）。每轮把新事实并入，直到不再产生新事实或达到
   `max_rounds=32`（防死循环）。每条事实都记录 `rule_id` 与 `from_evidence`/
   `from_facts`，可完整回溯「哪条规则用哪些证据推出这条事实」。
4. **确定性**：规则按声明顺序求值、事实按产生顺序编号 f1/f2…、去重键含排序后的
   变量；同一输入两次运行得到完全相同的 facts/trace。

内置规则包：
- `FAILURE_RULES`：Python 失败（缺模块/缺符号/相对导入/语法错/缺依赖）、测试失败
  （断言值不一致/失败用例）、超时、契约缺失（文件/符号/入口）、路径（文件不存在/
  权限）、编码，以及跨类别链接（导入阻塞测试、编码破坏测试等）；
- `PLANNING_RULES`：规划风险（缺验收、缺测试、无界重试、依赖未固定、大爆炸改动、
  无回滚）。
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

__all__ = [
    "Rule",
    "Fact",
    "EngineResult",
    "RuleEngine",
    "FAILURE_RULES",
    "PLANNING_RULES",
    "default_rules",
    "render_template",
    "evaluate_text",
    "MAX_ROUNDS",
    "MAX_REQUIRE_COMBOS",
]

#: 前向链最大轮数（防止规则环导致无限推理）。
MAX_ROUNDS = 32
#: 单条链式规则最多枚举的事实组合数（防止组合爆炸）。
MAX_REQUIRE_COMBOS = 2048

_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_FACT_ID_RE = re.compile(r"^f(\d+)$")


@dataclass(frozen=True)
class Rule:
    """一条确定性推理规则。

    文本规则：`patterns` 非空 → 对每段观测文本做「全部正则均命中」的子集匹配；
    链式规则：`requires` 非空 → 要求对应 fact_type 的事实同时存在（可跨观测/跨轮）。
    `hypothesis` 非空表示该规则产出的是一条**假设**（候选根因），否则是中性证据事实。
    """

    rule_id: str
    category: str = ""
    produces: str = ""
    patterns: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    same_vars: tuple[str, ...] = ()
    hypothesis: str = ""
    hypothesis_plain: str = ""
    prior: float = 0.0
    weight: float = 1.0
    polarity: int = 1
    target_fact_type: str = ""
    probe: str = ""
    tags: tuple[str, ...] = ()

    @property
    def is_text_rule(self) -> bool:
        return bool(self.patterns)

    @property
    def is_chain_rule(self) -> bool:
        return bool(self.requires)


@dataclass
class Fact:
    """规则派生的事实（含完整 provenance）。"""

    fact_id: str
    fact_type: str
    category: str = ""
    values: dict[str, str] = field(default_factory=dict)
    rule_id: str = ""
    from_evidence: list[str] = field(default_factory=list)
    from_facts: list[str] = field(default_factory=list)
    polarity: int = 1
    weight: float = 1.0
    prior: float = 0.0
    hypothesis: str = ""
    probe: str = ""
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "fact_type": self.fact_type,
            "category": self.category,
            "values": dict(self.values),
            "rule_id": self.rule_id,
            "from_evidence": list(self.from_evidence),
            "from_facts": list(self.from_facts),
            "polarity": int(self.polarity),
            "weight": round(float(self.weight), 6),
            "prior": round(float(self.prior), 6),
            "hypothesis": self.hypothesis,
            "probe": self.probe,
            "tags": list(self.tags),
            "meta": dict(self.meta),
        }


@dataclass
class EngineResult:
    """一次前向链推理的完整结果（facts + trace + 观测）。"""

    observations: list[dict[str, str]] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    rules_fired: list[str] = field(default_factory=list)
    rounds: int = 0

    # -------------------------------------------------------------- 查询
    def facts_of_type(self, fact_type: str) -> list[Fact]:
        return [fact for fact in self.facts if fact.fact_type == fact_type]

    def fact(self, fact_id: str) -> Fact | None:
        for fact in self.facts:
            if fact.fact_id == fact_id:
                return fact
        return None

    def hypotheses(self) -> list[Fact]:
        """产出假设的事实（按产生顺序）。"""

        return [fact for fact in self.facts if fact.hypothesis and fact.polarity > 0]

    def evidence_of(self, fact_ids: Iterable[str]) -> list[str]:
        """递归展开事实依赖的观测 id（去重保序）。"""

        result: list[str] = []
        seen: set[str] = set()

        def walk(current: str) -> None:
            if current in seen:
                return
            seen.add(current)
            fact = self.fact(current)
            if fact is None:
                return
            for evidence_id in fact.from_evidence:
                if evidence_id not in result:
                    result.append(evidence_id)
            for parent in fact.from_facts:
                walk(parent)

        for fact_id in fact_ids:
            walk(str(fact_id))
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "observations": [dict(item) for item in self.observations],
            "facts": [fact.to_dict() for fact in self.facts],
            "trace": [dict(item) for item in self.trace],
            "rules_fired": list(self.rules_fired),
            "rounds": int(self.rounds),
        }


class RuleEngine:
    """前向链规则引擎（文本规则一轮，链式规则迭代到 fixpoint）。"""

    def __init__(self, rules: Sequence[Rule], *, max_rounds: int = MAX_ROUNDS) -> None:
        self.rules: list[Rule] = list(rules)
        self.max_rounds = max(1, int(max_rounds))
        self._text_rules = [rule for rule in self.rules if rule.is_text_rule]
        self._chain_rules = [rule for rule in self.rules if rule.is_chain_rule]

    # -------------------------------------------------------------- 主流程
    def run(self, observations: Sequence[dict[str, str] | str]) -> EngineResult:
        """对观测文本执行推理；返回 facts/trace/rules_fired/rounds。"""

        normalized = _normalize_observations(observations)
        result = EngineResult(observations=normalized)
        index: dict[tuple[Any, ...], Fact] = {}
        rounds = 0

        # 第 1 轮：文本规则（对每段观测做 pattern 子集匹配）
        for observation in normalized:
            text = observation["text"]
            for rule in self._text_rules:
                bound = match_rule(rule, text)
                if bound is None:
                    continue
                self._add_fact(
                    result,
                    index,
                    rule,
                    values=bound,
                    from_evidence=[observation["id"]],
                    round_no=1,
                    source_text=text,
                )
        rounds = 1 if normalized else 0
        fired_combos: set[tuple[str, tuple[str, ...]]] = set()

        # 后续轮：链式规则，fixpoint ≤ max_rounds（同一组合只触发一次，防止 trace 膨胀）
        while normalized and rounds < self.max_rounds:
            fired_any = False
            for rule in self._chain_rules:
                for combo, values in self._match_requires(rule, result.facts):
                    combo_key = (rule.rule_id, tuple(sorted(item.fact_id for item in combo)))
                    if combo_key in fired_combos:
                        continue
                    fired_combos.add(combo_key)
                    meta: dict[str, Any] = {}
                    if rule.target_fact_type:
                        target_fact = next(
                            (item for item in combo if item.fact_type == rule.target_fact_type), None
                        )
                        if target_fact is not None:
                            meta["target_fact"] = target_fact.fact_id
                            meta["contradict_source_facts"] = [
                                item.fact_id for item in combo if item.fact_id != target_fact.fact_id
                            ]
                    self._add_fact(
                        result,
                        index,
                        rule,
                        values=values,
                        from_facts=[item.fact_id for item in combo],
                        round_no=rounds + 1,
                        meta=meta,
                    )
                    fired_any = True
            if not fired_any:
                break
            rounds += 1

        result.rounds = rounds
        return result

    # -------------------------------------------------------------- 事实写入
    def _add_fact(
        self,
        result: EngineResult,
        index: dict[tuple[Any, ...], Fact],
        rule: Rule,
        *,
        values: dict[str, str],
        from_evidence: list[str] | None = None,
        from_facts: list[str] | None = None,
        round_no: int = 1,
        meta: dict[str, Any] | None = None,
        source_text: str = "",
    ) -> tuple[Fact, bool]:
        """写入事实；已存在同键事实时合并 provenance 并返回 (fact, False)。"""

        values = {str(key): str(value) for key, value in (values or {}).items()}
        key = (
            rule.produces,
            int(rule.polarity),
            rule.target_fact_type,
            tuple(sorted(values.items())),
        )
        existing = index.get(key)
        if existing is not None:
            for evidence_id in from_evidence or []:
                if evidence_id not in existing.from_evidence:
                    existing.from_evidence.append(evidence_id)
            for fact_id in from_facts or []:
                if fact_id not in existing.from_facts:
                    existing.from_facts.append(fact_id)
            result.trace.append(
                {
                    "round": round_no,
                    "rule": rule.rule_id,
                    "fact": existing.fact_id,
                    "merged": True,
                    "values": values,
                    "from_evidence": list(from_evidence or []),
                    "from_facts": list(from_facts or []),
                }
            )
            self._mark_fired(result, rule.rule_id)
            return existing, False

        fact_id = f"f{len(result.facts) + 1}"
        rendered = ""
        if rule.hypothesis:
            rendered = render_template(rule.hypothesis, values, plain=rule.hypothesis_plain)
        probe_text = render_template(rule.probe, values) if rule.probe else ""
        fact = Fact(
            fact_id=fact_id,
            fact_type=rule.produces,
            category=rule.category,
            values=values,
            rule_id=rule.rule_id,
            from_evidence=list(from_evidence or []),
            from_facts=list(from_facts or []),
            polarity=int(rule.polarity),
            weight=round(float(rule.weight), 6),
            prior=round(float(rule.prior), 6),
            hypothesis=rendered,
            probe=probe_text,
            tags=list(rule.tags),
            meta=dict(meta or {}),
        )
        if source_text:
            fact.meta["source_text"] = source_text[:400]
        result.facts.append(fact)
        index[key] = fact
        result.trace.append(
            {
                "round": round_no,
                "rule": rule.rule_id,
                "fact": fact.fact_id,
                "merged": False,
                "values": values,
                "from_evidence": list(from_evidence or []),
                "from_facts": list(from_facts or []),
            }
        )
        self._mark_fired(result, rule.rule_id)
        return fact, True

    @staticmethod
    def _mark_fired(result: EngineResult, rule_id: str) -> None:
        if rule_id and rule_id not in result.rules_fired:
            result.rules_fired.append(rule_id)

    # -------------------------------------------------------------- 链式匹配
    def _match_requires(
        self, rule: Rule, facts: Sequence[Fact]
    ) -> Iterable[tuple[list[Fact], dict[str, str]]]:
        pools: list[list[Fact]] = []
        for fact_type in rule.requires:
            pool = [fact for fact in facts if fact.fact_type == fact_type]
            if not pool:
                return []
            pools.append(pool)
        total = 1
        for pool in pools:
            total *= len(pool)
        if total > MAX_REQUIRE_COMBOS:
            # 确定性截断：每池只取前若干条（事实按产生顺序，稳定）
            limit = max(1, MAX_REQUIRE_COMBOS ** (1 / max(1, len(pools))))
            pools = [pool[: int(limit)] for pool in pools]
        matches: list[tuple[list[Fact], dict[str, str]]] = []
        for combo in itertools.product(*pools):
            values: dict[str, str] = {}
            conflict = False
            same_seen: dict[str, str] = {}
            for fact in combo:
                for name in rule.same_vars:
                    if name not in fact.values:
                        continue
                    if name in same_seen and same_seen[name] != fact.values[name]:
                        conflict = True
                        break
                    same_seen[name] = fact.values[name]
                if conflict:
                    break
                for name, value in fact.values.items():
                    if name in values and values[name] != value:
                        conflict = True
                        break
                    values[name] = value
                if conflict:
                    break
            if conflict:
                continue
            matches.append((list(combo), values))
        return matches


# ---------------------------------------------------------------------------
# 模板渲染
# ---------------------------------------------------------------------------
def render_template(template: str, values: dict[str, str], *, plain: str = "") -> str:
    """把 `$变量` 替换为绑定值；任一变量缺失时退回 plain（无 plain 则保留原样）。"""

    if not template:
        return ""
    used = _VAR_RE.findall(template)
    if used and not all(name in values for name in used):
        return plain or template
    return _VAR_RE.sub(lambda match: str(values.get(match.group(1), match.group(0))), template)


def match_rule(rule: Rule, text: str) -> dict[str, str] | None:
    """pattern 子集匹配：全部正则命中才返回合并后的变量绑定，否则 None。"""

    if not rule.patterns or not text:
        return None
    values: dict[str, str] = {}
    for pattern in rule.patterns:
        try:
            regex = re.compile(pattern, re.MULTILINE)
        except re.error:  # pragma: no cover - 内置规则已校验，自定义规则容错
            return None
        match = regex.search(text)
        if match is None:
            return None
        for name, value in match.groupdict().items():
            if value is None:
                continue
            value = str(value).strip()
            if name in values and values[name] != value:
                return None
            values[name] = value
    return values


def _normalize_observations(
    observations: Sequence[dict[str, str] | str],
) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for index, item in enumerate(observations):
        if isinstance(item, dict):
            text = str(item.get("text") or "")
            obs_id = str(item.get("id") or f"obs{index + 1}")
        else:
            text = str(item or "")
            obs_id = f"obs{index + 1}"
        if not text.strip():
            continue
        normalized.append({"id": obs_id, "text": text})
    return normalized


def evaluate_text(
    text: str,
    rules: Sequence[Rule] | None = None,
    *,
    max_blocks: int = 20,
    max_rounds: int = MAX_ROUNDS,
) -> EngineResult:
    """便捷入口：把文本切成观测块后执行规则引擎（确定性切块）。"""

    blocks = split_observations(text, max_blocks=max_blocks)
    observations = [{"id": f"ev{index + 1}", "text": block} for index, block in enumerate(blocks)]
    engine = RuleEngine(list(rules) if rules is not None else default_rules(), max_rounds=max_rounds)
    return engine.run(observations)


def split_observations(text: str, *, max_blocks: int = 20) -> list[str]:
    """把原始文本切成确定性观测块：先按空行分块，超长块再按行分组。"""

    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []
    blocks = [block.strip() for block in re.split(r"\n\s*\n", cleaned) if block.strip()]
    expanded: list[str] = []
    for block in blocks:
        if len(block) <= 2000:
            expanded.append(block)
            continue
        lines = block.splitlines()
        for start in range(0, len(lines), 40):
            chunk = "\n".join(lines[start : start + 40]).strip()
            if chunk:
                expanded.append(chunk)
    return expanded[: max(1, int(max_blocks))]


# ---------------------------------------------------------------------------
# 内置规则包
# ---------------------------------------------------------------------------
FAILURE_RULES: tuple[Rule, ...] = (
    Rule(
        rule_id="py.import.module_missing",
        category="import_error",
        produces="missing_module",
        patterns=(r"No module named ['\"](?P<module>[A-Za-z0-9_.\-]+)['\"]",),
        hypothesis="缺少模块 $module（未安装或导入路径错误）",
        prior=0.5,
        weight=1.2,
        probe='python -c "import $module"',
        tags=("python", "import"),
    ),
    Rule(
        rule_id="py.import.symbol_missing",
        category="import_error",
        produces="missing_symbol",
        patterns=(
            r"cannot import name ['\"](?P<symbol>[A-Za-z0-9_]+)['\"]"
            r" from ['\"](?P<module>[A-Za-z0-9_.]+)['\"]",
        ),
        hypothesis="模块 $module 中不存在符号 $symbol（版本不匹配或接口改名）",
        prior=0.5,
        weight=1.2,
        probe='python -c "from $module import $symbol"',
        tags=("python", "import"),
    ),
    Rule(
        rule_id="py.import.relative",
        category="import_error",
        produces="relative_import",
        patterns=(r"attempted relative import with no known parent package",),
        hypothesis="相对导入在非包上下文执行（应以包方式运行或改为绝对导入）",
        prior=0.5,
        weight=1.2,
        tags=("python", "import"),
    ),
    # ---- 运行时异常（第 45 轮补：这些是最常见的 Python 报错，此前**全部未分类**，
    #       diagnose 直接回「没有候选假设 / 置信度 0」，等于对最常见的排障场景失明）----
    Rule(
        rule_id="py.runtime.key_error",
        category="runtime_error",
        produces="key_error",
        patterns=(r"KeyError:\s*['\"]?(?P<key>[^'\"\n]{1,60})['\"]?",),
        hypothesis="字典/映射缺少键 $key（键名拼错、数据缺字段，或用 .get() 兜底）",
        prior=0.55,
        weight=1.2,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.index_error",
        category="runtime_error",
        produces="index_error",
        patterns=(r"IndexError:\s*(?P<detail>[^\n]{0,80})",),
        hypothesis="序列下标越界 $detail（长度判断缺失或循环边界 off-by-one）",
        prior=0.55,
        weight=1.2,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.attribute_error",
        category="runtime_error",
        produces="attribute_error",
        # 注意不要把开头的引号吃掉：`AttributeError: 'NoneType' object has no attribute 'x'`
        # 里那对引号是错误信息的一部分，用 ['\"]? 会在替换后变成 `NoneType' object ...`
        patterns=(r"AttributeError:\s*(?P<detail>[^\n]{0,100})",),
        hypothesis="对象没有该属性/方法：$detail（类型不符、名字拼错，或 None 上取属性）",
        prior=0.55,
        weight=1.2,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.type_error",
        category="runtime_error",
        produces="type_error",
        patterns=(r"TypeError:\s*(?P<detail>[^\n]{0,120})",),
        hypothesis="类型不匹配：$detail（参数个数/类型错误，或把 str 与数字混用）",
        prior=0.5,
        weight=1.2,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.value_error",
        category="runtime_error",
        produces="value_error",
        patterns=(r"ValueError:\s*(?P<detail>[^\n]{0,120})",),
        hypothesis="值不合法：$detail（输入格式/范围问题，需校验后重试）",
        prior=0.5,
        weight=1.1,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.zero_division",
        category="runtime_error",
        produces="zero_division",
        patterns=(r"(?:ZeroDivisionError|division by zero)",),
        hypothesis="除数为 0（分母数据为空/全零，或均值计算前没判空）",
        prior=0.6,
        weight=1.25,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.unbound_local",
        category="runtime_error",
        produces="unbound_local",
        patterns=(r"(?:UnboundLocalError|local variable '[^']+' referenced before assignment)",),
        hypothesis="局部变量在赋值前被引用（分支里漏赋值，或作用域/闭包写错）",
        prior=0.6,
        weight=1.25,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="py.runtime.recursion",
        category="runtime_error",
        produces="recursion",
        patterns=(r"(?:RecursionError|maximum recursion depth exceeded)",),
        hypothesis="递归过深（缺终止条件或深链结构未改迭代）",
        prior=0.6,
        weight=1.25,
        tags=("python", "runtime"),
    ),
    Rule(
        rule_id="net.connection_error",
        category="network_error",
        produces="connection_error",
        patterns=(
            r"(?:ConnectionError|ConnectionRefusedError|ConnectionResetError|"
            r"NewConnectionError|Max retries exceeded|Temporary failure in name resolution|"
            r"Name or service not known|getaddrinfo failed)",
        ),
        hypothesis="网络连接失败（目标未启动、端口/域名错，或代理/DNS 不可用）",
        prior=0.55,
        weight=1.2,
        tags=("network",),
    ),
    Rule(
        rule_id="net.timeout_error",
        category="timeout",
        produces="read_timeout",
        patterns=(r"(?:TimeoutError|timed out|ReadTimeout|ConnectTimeout)",),
        hypothesis="请求超时（服务慢/无响应，或超时阈值过小）",
        prior=0.55,
        weight=1.2,
        tags=("network", "timeout"),
    ),
    Rule(
        rule_id="py.compile.syntax",
        category="compile_error",
        produces="syntax_error",
        patterns=(
            r"(?:SyntaxError|IndentationError|TabError|invalid syntax|expected an indented block)",
            r'(?:File "(?P<file>[^"]+\.py)", line (?P<line>\d+))?',
        ),
        hypothesis="语法错误位于 $file 第 $line 行",
        hypothesis_plain="存在语法错误（未解析到文件/行号）",
        prior=0.6,
        weight=1.3,
        probe="python -m py_compile $file",
        tags=("python", "compile"),
    ),
    Rule(
        rule_id="py.dep.install_blocked",
        category="dependency_missing",
        produces="install_blocked",
        patterns=(
            r"(?:No matching distribution found for|"
            r"Could not find a version that satisfies the requirement)\s*"
            r"(?P<package>[A-Za-z0-9_.\-]+)",
        ),
        hypothesis="依赖 $package 不可安装（版本不存在/索引不可用/离线）",
        prior=0.6,
        weight=1.3,
        probe="pip install $package",
        tags=("python", "dependency"),
    ),
    Rule(
        rule_id="py.dep.not_installed",
        category="dependency_missing",
        produces="missing_dependency",
        patterns=(r"ERROR: (?P<package>[A-Za-z0-9_.\-]+) is not installed",),
        hypothesis="依赖 $package 未安装或未声明",
        prior=0.6,
        weight=1.2,
        tags=("python", "dependency"),
    ),
    Rule(
        rule_id="test.assert_mismatch",
        category="test_failure",
        produces="assert_mismatch",
        patterns=(
            r"AssertionError:\s*assert\s+(?P<actual>[^\n=]+?)\s*==\s*(?P<expected>[^\n,]+)",
        ),
        hypothesis="实现返回值 $actual 与预期 $expected 不一致",
        prior=0.4,
        weight=1.1,
        tags=("test",),
    ),
    Rule(
        rule_id="test.failed_case",
        category="test_failure",
        produces="failed_test_case",
        patterns=(r"(?m)^FAILED\s+(?P<test>[^\s]+)",),
        hypothesis="测试用例 $test 失败（实现与断言不一致）",
        prior=0.4,
        weight=1.0,
        tags=("test",),
    ),
    Rule(
        rule_id="exec.timeout",
        category="timeout",
        produces="timeout",
        patterns=(r"(?i)(?:timed out|timed_out|timeouterror|超时|超过时限)",),
        hypothesis="执行超时：死循环/阻塞 I/O/性能不足",
        prior=0.5,
        weight=1.2,
        probe="缩小执行范围并计时（单测试/单文件）",
        tags=("exec", "timeout"),
    ),
    Rule(
        rule_id="contract.missing_files",
        category="missing_file",
        produces="contract_missing_files",
        patterns=(r"(?:缺文件|缺失文件|文件缺失|missing_file)[:：][ \t]*(?P<files>[^\n；;]+)",),
        hypothesis="契约要求文件缺失：$files",
        prior=0.6,
        weight=1.2,
        tags=("contract",),
    ),
    Rule(
        rule_id="contract.missing_symbols",
        category="missing_file",
        produces="contract_missing_symbols",
        patterns=(r"缺符号[:：][ \t]*(?P<symbols>[^\n；;]+)",),
        hypothesis="契约要求的公开符号缺失：$symbols",
        prior=0.6,
        weight=1.15,
        tags=("contract",),
    ),
    Rule(
        rule_id="contract.missing_symbols_en",
        category="missing_file",
        produces="contract_missing_symbols_en",
        patterns=(r"(?i)missing symbol [`'\"]?(?P<symbol>[A-Za-z_][A-Za-z0-9_.]*)",),
        hypothesis="契约要求符号 $symbol 缺失（symbol missing）",
        prior=0.6,
        weight=1.2,
        tags=("contract",),
    ),
    Rule(
        rule_id="contract.entry_missing_en",
        category="entry_failure",
        produces="entry_missing_en",
        patterns=(
            r"(?i)(?:entry point not found|missing entry point|entry smoke failed|entry missing)",
        ),
        hypothesis="契约/烟测要求的入口缺失或不可用（entry missing）",
        prior=0.5,
        weight=1.1,
        tags=("contract", "entry"),
    ),
    Rule(
        rule_id="contract.entry_missing",
        category="entry_failure",
        produces="entry_missing",
        patterns=(r"(?:entry_missing|入口文件缺失|找不到入口|entry 文件缺失)",),
        hypothesis="契约约定入口缺失（main.py/app.py/cli.py 不存在）",
        prior=0.6,
        weight=1.2,
        tags=("contract", "entry"),
    ),
    Rule(
        rule_id="entry.smoke_failure",
        category="entry_failure",
        produces="entry_failure",
        patterns=(
            r"(?:入口冒烟失败|--help[^\n]*(?:返回码|返回|rc|exit code|returncode)\s*(?P<rc>[1-9]\d*))",
        ),
        hypothesis="入口 --help/启动冒烟失败（语法/import/参数解析问题）",
        prior=0.5,
        weight=1.1,
        tags=("entry",),
    ),
    Rule(
        rule_id="fs.not_found",
        category="path_error",
        produces="file_not_found",
        patterns=(r"FileNotFoundError[^\n]*['\"](?P<path>[^'\"]+)['\"]",),
        hypothesis="运行时找不到路径 $path（路径/工作目录错误）",
        prior=0.5,
        weight=1.1,
        tags=("fs", "path"),
    ),
    Rule(
        rule_id="fs.permission_denied",
        category="path_error",
        produces="permission_denied",
        patterns=(r"(?i)(?:PermissionError|Permission denied|拒绝访问)",),
        hypothesis="文件权限/占用导致操作被拒绝",
        prior=0.5,
        weight=1.05,
        tags=("fs", "path"),
    ),
    Rule(
        rule_id="encoding.mismatch",
        category="encoding_error",
        produces="encoding_error",
        patterns=(
            r"(?i)(?:UnicodeDecodeError|UnicodeEncodeError|gbk codec|utf-8 codec|编码错误|\bBOM\b)",
        ),
        hypothesis="编码不一致（UTF-8/GBK 或 BOM）导致读写失败",
        prior=0.5,
        weight=1.15,
        probe="用 UTF-8 无 BOM 重新读写并校验",
        tags=("encoding",),
    ),
    Rule(
        rule_id="py.env.module_installed",
        produces="module_installed",
        patterns=(
            r"(?is)pip show\s+(?P<module>[A-Za-z0-9_.\-]+).*?(?:Version|版本)[:：]\s*(?P<version>[^\n]+)",
        ),
        weight=1.0,
        tags=("python", "env", "contradict"),
    ),
    Rule(
        rule_id="py.env.successfully_installed",
        produces="module_installed",
        patterns=(r"Successfully installed (?P<module>[A-Za-z0-9_.\-]+)-(?P<version>\d[^\s]*)",),
        weight=1.0,
        tags=("python", "env", "contradict"),
    ),
    Rule(
        rule_id="chain.contradict.import_installed",
        produces="contradiction_import_installed",
        requires=("missing_module", "module_installed"),
        same_vars=("module",),
        polarity=-1,
        target_fact_type="missing_module",
        weight=1.5,
        tags=("chain", "contradiction"),
    ),
    Rule(
        rule_id="chain.import_blocks_tests",
        category="import_error",
        produces="blocked_by_import",
        requires=("failed_test_case", "missing_module"),
        hypothesis="测试失败由导入错误导致（先修模块 $module 再复跑测试）",
        prior=0.4,
        weight=1.0,
        tags=("chain", "import", "test"),
    ),
    Rule(
        rule_id="chain.encoding_breaks_tests",
        category="encoding_error",
        produces="encoding_in_tests",
        requires=("failed_test_case", "encoding_error"),
        hypothesis="测试失败源于编码不一致（统一 UTF-8 后复跑）",
        prior=0.3,
        weight=1.0,
        tags=("chain", "encoding", "test"),
    ),
    Rule(
        rule_id="chain.symbol_version_mismatch",
        category="import_error",
        produces="symbol_version_mismatch",
        requires=("missing_symbol",),
        hypothesis="符号缺失多由依赖版本不匹配引起（固定版本后重装）",
        prior=0.25,
        weight=0.9,
        tags=("chain", "import", "dependency"),
    ),
)

PLANNING_RULES: tuple[Rule, ...] = (
    Rule(
        rule_id="plan.no_acceptance",
        category="planning_risk",
        produces="plan_missing_acceptance",
        patterns=(
            r"(?:验收(?:标准)?|acceptance)[^\n]{0,8}(?:缺失|未定义|待补|为空|没有)"
            r"|(?:没有|缺少|无)\s*(?:验收标准|验收)",
        ),
        hypothesis="计划缺少可执行验收标准（无法判定完成）",
        prior=0.3,
        weight=1.1,
        tags=("plan", "risk", "acceptance"),
    ),
    Rule(
        rule_id="plan.no_tests",
        category="planning_risk",
        produces="plan_missing_tests",
        patterns=(r"(?:没有测试|不含测试|缺少测试|无测试|no tests)",),
        hypothesis="计划缺少测试任务（质量无法验证）",
        prior=0.3,
        weight=1.0,
        tags=("plan", "risk", "test"),
    ),
    Rule(
        rule_id="plan.unbounded_retry",
        category="planning_risk",
        produces="plan_unbounded_retry",
        patterns=(r"(?:无限重试|不设上限|没有上限|无上限|retry forever)",),
        hypothesis="修复/重试缺少上限（可能死循环与成本失控）",
        prior=0.3,
        weight=1.05,
        tags=("plan", "risk", "retry"),
    ),
    Rule(
        rule_id="plan.unpinned_deps",
        category="planning_risk",
        produces="plan_unpinned_deps",
        patterns=(r"(?:依赖未固定|版本未固定|不锁版本|latest)",),
        hypothesis="依赖版本未固定（构建不可复现）",
        prior=0.25,
        weight=1.0,
        tags=("plan", "risk", "dependency"),
    ),
    Rule(
        rule_id="plan.big_bang_change",
        category="planning_risk",
        produces="plan_big_bang_change",
        patterns=(r"(?:一次性(?:全部)?完成|整体重写|大重写|big bang)",),
        hypothesis="大爆炸式改动（缺少分阶段验证与回滚点）",
        prior=0.25,
        weight=1.0,
        tags=("plan", "risk", "change"),
    ),
    Rule(
        rule_id="plan.no_rollback",
        category="planning_risk",
        produces="plan_no_rollback",
        patterns=(r"(?:没有回滚|无回滚|不可回滚|缺少回滚)",),
        hypothesis="缺少回滚方案（失败后难以恢复）",
        prior=0.25,
        weight=1.0,
        tags=("plan", "risk", "rollback"),
    ),
)


def default_rules() -> tuple[Rule, ...]:
    """默认规则包：失败归因 + 规划风险。"""

    return FAILURE_RULES + PLANNING_RULES
