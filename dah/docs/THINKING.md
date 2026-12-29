# 可输出的「大声思考」（`dah/think.py` + reason 思考转写）

> 用户诉求：把内部决策过程**可输出地**讲出来（"大声思考"）。
> DAH 的做法不是让 LLM 生成一段"思考文本"，而是把**真实决策步骤**（规则命中、证据、
> 假设后验、最小诊断集、探针、决策评分）逐条转写成结构化思考流：
> **每一步都能追到来源字段**，数字不是编的。

## 1. 为什么可信

| 普通"思考输出" | DAH 思考流 |
|---|---|
| LLM 事后生成一段解释，可能编造理由/数字 | 每步由 `step()` 显式写入，`detail` 里标注来源字段（如 `hypotheses[0].posterior`） |
| 思考与真实执行不一致，无法验证 | 思考项与 `ReasoningResult/DecisionResult` 字段一一对应；单测断言数字相等 |
| 无审计轨迹 | `Thought` 有连续 `seq`、`ts`、`evidence` 证据 id；JSONL 追加落盘 |
| 失败时也"编一个原因" | 空证据时只输出「不编造、不生成根因」的结论，不产生假设/探针步骤 |

## 2. 数据流

```
真实决策步骤
  reason/analyze_text ──► ReasoningResult{hypotheses, evidence_chain, trace, next_probe, …}
  reason/rank_options ──► DecisionResult{criteria, options, sensitivity, robust, winner, …}
        │
        ├─(1) reasoning_thoughts(result) -> list[dict]   固定键 {kind,title,detail,evidence,decision,confidence}
        ├─(2) decision_thoughts(result)  -> list[dict]   同上（非决策结果返回 []）
        ├─(3) record_reasoning(trace, result) / record_decision(...)   逐条 trace.step(**item)
        └─(4) ThoughtTrace
                 ├─ 追加写 <workspace>/.dah/thoughts.jsonl（单行 JSON/步）
                 ├─ flush() 幂等
                 ├─ render() / render(verbose=True)  中文思考流
                 ├─ from_file(path)  载入历史并继续追加（seq 连续）
                 └─ summary()  步数/类别分布/置信度区间
```

## 3. 公开 API

### 3.1 `dah/think.py`（Lead 接线契约）

```python
from dah.think import Thought, ThoughtTrace

@dataclass
class Thought:
    seq: int; ts: str; kind: str; title: str; detail: str = ""
    evidence: list[str]; decision: str = ""
    confidence: float | None; ms: float | None; data: dict

class ThoughtTrace:
    def __init__(self, workspace=None, path=None, reporter=None)   # workspace → <ws>/.dah/thoughts.jsonl
    def step(kind, title, detail="", *, evidence=(), decision="",
             confidence=None, ms=None, data=None) -> Thought      # 有路径时立即追加落盘
    def flush() -> None                                            # 幂等：无待写内容不写重复行
    def to_list() -> list[dict]
    def render(*, verbose=False) -> str
    @classmethod
    def from_file(path) -> ThoughtTrace                            # 坏行跳过；可继续追加（seq 不乱）
    def summary() -> dict
```

### 3.2 思考转写（`dah/reason/explain.py`，可从 `dah.reason` 顶层导入）

```python
from dah.reason import analyze_text, reasoning_thoughts, decision_thoughts
from dah.reason.thoughts import record_reasoning, record_decision

result = analyze_text(error_text)                 # ReasoningResult（dict-like）
thoughts = reasoning_thoughts(result)             # list[dict]，固定键
# 每项：{"kind","title","detail","evidence","decision","confidence"}
```

`decision_thoughts(result)` 接受 `DecisionResult` / 含 decision 结论的 `ReasoningResult` /
dict；非决策输入返回 `[]`（不编造决策）。

### 3.3 CLI / MCP 接线示例（Lead 侧）

```python
from dah import think
from dah.reason import analyze_text, reasoning_thoughts

trace = think.ThoughtTrace(workspace=workspace)
for item in reasoning_thoughts(analyze_text(text)):
    trace.step(item["kind"], item["title"], item["detail"],
               evidence=item["evidence"], decision=item["decision"],
               confidence=item["confidence"])
trace.flush()
print(trace.render())
```

## 4. 真实样例

输入（`analyze_text` 失败归因）：

```text
Traceback (most recent call last):
  File "main.py", line 3, in <module>
    import requests
ModuleNotFoundError: No module named 'requests'
```

`reasoning_thoughts(result)` → `record_reasoning(trace, result)` → `trace.render()` 前 20 行：

```text
# 思考流（共 8 步）
1. [观测] 抽取观测与证据
   细节：问题：Traceback (most recent call last):；命中规则 1 条（rules_fired）、证据链 2 行（evidence_chain）、推导轨迹 1 条（trace）
   证据：[ev1]
2. [规则] 规则 py.import.module_missing 命中（第 1 轮）
   细节：产出事实 f1（trace[0].fact）；变量 {'module': 'requests'}（trace[0].values）；来源证据 ['ev1']、依赖事实 无
   证据：[ev1]
3. [假设] 假设 [h1] 缺少模块 requests（未安装或导入路径错误）
   细节：后验 0.846（hypotheses[0].posterior）；log-odds 1.700（log_odds）、先验 0.500（prior_log_odds）；支持 1 条（support）、反驳 0 条（contradict）；规则：py.import.module_missing（rule_ids）
   证据：[ev1]
   置信度：0.846
4. [假设] 假设 [h2] 其他未归因原因（证据不足，需要更多验证）
   细节：后验 0.154（hypotheses[1].posterior）；log-odds 0.000（log_odds）、先验 0.000（prior_log_odds）；支持 0 条（support）、反驳 0 条（contradict）；规则：（无）（rule_ids）
   置信度：0.154
5. [诊断] 最小诊断集
   细节：h1（minimal_diagnoses，共 1 个同基数解）
   证据：[h1]
6. [待验证] 待验证
   细节：执行探针验证「import_error」：python -c "import requests"（期望信息增益 0.298）（pending_checks，共 1 条）
7. [探针] 下一步探针
```

落盘的一行 JSONL（`<workspace>/.dah/thoughts.jsonl`，每步一行，追加）：

```json
{"seq": 1, "ts": "2026-11-18T22:37:55", "kind": "observation", "title": "抽取观测与证据", "detail": "问题：Traceback (most recent call last):；命中规则 1 条（rules_fired）、证据链 2 行（evidence_chain）、推导轨迹 1 条（trace）", "evidence": ["ev1"], "decision": "", "confidence": null, "ms": null, "data": {}}
```

`trace.summary()`：

```text
{'steps': 8, 'kinds': {'conclusion': 1, 'diagnosis': 1, 'hypothesis': 2, 'observation': 1,
 'pending': 1, 'probe': 1, 'rule': 1}, 'evidence_unique': 2, 'decisions': 2,
 'confidence': {'min': 0.154465, 'max': 0.845535, 'avg': 0.615178},
 'ms_total': 0.0, 'path': '.../.dah/thoughts.jsonl'}
```

## 5. 数值来源映射（不是编的）

| 思考流里的值 | 真实来源字段 |
|---|---|
| 后验 `0.846` | `result.hypotheses[0].posterior`（= 0.845535，渲染保留 3 位） |
| log-odds `1.700` / 先验 `0.500` | `hypotheses[0].log_odds` / `hypotheses[0].prior_log_odds` |
| 支持/反驳条数 | `len(hypotheses[0].support)` / `len(contradict)` |
| 命中规则 `1 条` | `result.rules_fired` |
| 证据链 `2 行` / 轨迹 `1 条` | `len(result.evidence_chain)` / `len(result.trace)` |
| 探针 EIG `0.298` | `result.next_probe.expected_information_gain`（= 0.297641） |
| 最小诊断集 `h1` | `result.minimal_diagnoses`（= `[['h1']]`） |
| 观测证据 `[ev1]` | `trace[].from_evidence` / `evidence_chain` 中的引用 id |
| 决策综合分/加权和/TOPSIS | `DecisionResult.options[].combined/weighted_sum/topsis` |
| 敏感度翻盘 Δ | `DecisionResult.sensitivity[].flip_delta/direction/new_winner` |
| 稳健判定 | `DecisionResult.robust` |

## 6. 确定性 / 边界（诚实声明）

- **确定性**：`render()` 只按 `seq` 顺序拼装字段，同一 trace 两次渲染完全相同；`to_list()`
  顺序稳定；`flush()` 幂等（重复调用不写重复行）。
- **不编造**：空输入/空证据时 `reasoning_thoughts` 只输出「不生成根因」的结论，
  不产生 `hypothesis`/`probe` 步骤；非决策结果调用 `decision_thoughts` 返回空列表。
- **不替代推理**：思考流只做「结果 → 步骤」的转写；推理本身在 `dah/reason`
  （见 [`docs/REASONING.md`](REASONING.md)），本条链路不做任何新计算。
- **落盘只追加**：`<workspace>/.dah/thoughts.jsonl` 用追加模式；同一文件再次运行时
  `ThoughtTrace(workspace=...)` 会从已有最大 `seq` 继续编号，`from_file()` 载入历史后
  可无损继续追加。
- `reporter` 回调抛异常不会打断思考流（只上报不改变步骤）。

## 7. 测试与验收

```bat
<slm2-root>\.venv\Scripts\python.exe -m pytest tests/test_think.py -q -o addopts=""
```

当前结果：**25 passed**（覆盖 JSONL 追加、seq 连续、flush 幂等、from_file 往返、
render 关键字段、空证据不编造、reasoning/decision 数值来源、spec/risk 委托与原始
critique/risk payload 转写、record_* 接线）。
