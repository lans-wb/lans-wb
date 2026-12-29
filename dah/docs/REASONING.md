# 推理引擎（`dah/reason`）：没有 LLM 的"思考深度"

> 用户诉求原话：*"思考深度/推理非常需要操作。"*
> 这里不做"看起来像推理"的 if-else 分类，而是四件可审计、可复现的确定性机器：
> **证据图 → 规则前向链 → 溯因排序 + 最小诊断集 → 探针/决策**。

## 1. 为什么不是 LLM 的"想"

| 需求 | 普通做法（不可审计） | DAH 做法 |
|---|---|---|
| 从报错找原因 | 关键词 → 打标签 | 从文本抽**观测事实**，规则前向链推出**假设**，支持/反驳边合成 log-odds 后验 |
| 多个原因同时成立 | 只报第一个 | 枚举**最小诊断集**（覆盖全部观测的最小假设集合），给出所有同基数解 |
| 下一步查什么 | 固定清单 | 计算**期望信息增益**（EIG）挑最能区分假设的探针 |
| 决策选型 | 拍脑袋/权重藏起来 | 多准则加权和 + TOPSIS 接近度 + 支配检测 + **敏感度**（哪个权重改多少会翻盘） |
| 规格有没有坑 | 靠人读 | 确定性规则评审：缺目标/验收/约束冲突/模糊词/不可测验收 |
| 计划风险 | 泛泛而谈 | FMEA：RPN = severity × occurrence × detection（1–10 显式标尺） |

## 2. 数据流

```
文本/门禁报告/规格/计划
   │
   ├─(1) 观测抽取：规则 pattern 匹配 → Fact{type, fields, span}（含中英双语）
   ├─(2) 前向链：RuleEngine.run()  fixpoint ≤32 轮，$变量绑定 + same_vars 一致性，
   │            requires 链式依赖；每条推导记录 rule_id → provenance
   ├─(3) 图物化：EvidenceGraph（ev* 证据节点 / h* 假设节点；supports/contradicts/
   │            explains/precedes 边；rule 归属）
   ├─(4) 溯因：rank_hypotheses()  log-odds 合成（支持权重 × 置信度；矛盾 ×2.5 惩罚）
   │            → softmax 后验；同分用 id 稳定排序
   ├─(5) 最小诊断集：minimal_diagnoses()  覆盖全部正向观测的最小命中集（候选≤12/组合≤4096，
   │            同基数全解；超限标 truncated）
   ├─(6) 探针：next_probe()  EIG = H(先验) - E[H(后验)]（似然 0.9/0.1）
   └─(7) 组装：render_reasoning()  只引用结果内已有 ev/h id，不引入图外事实
```

## 3. 公开 API

```python
from dah.reason import (
    EvidenceGraph, RuleEngine, default_rules, FAILURE_RULES, PLANNING_RULES,
    rank_hypotheses, minimal_diagnoses, next_probe,
    rank_options,                                          # -> DecisionResult
    analyze_text, analyze_gate, critique_spec, risk_register,
    render_reasoning,
)

# 失败归因（文本或 guard 门禁报告）
r = analyze_text(error_text)                    # -> ReasoningResult
r = analyze_text(error_text, mode="failure")    # mode= 是 kind= 的兼容别名
r = analyze_gate(gate_payload)                  # 接受 guard report / GateSummary dict

# 规格评审 / 风险登记 / 决策
crit = critique_spec(spec_text_or_dict)         # {ok, score, findings[], stats, summary, text}
risks = risk_register(plan_dict_or_task_list)   # RiskRegister(list[dict])，含 RPN 排序
dec = rank_options(options, criteria=None, weights=None)   # DecisionResult

print(render_reasoning(r))     # 中文 markdown：结论/最小诊断集/证据链/矛盾/待验证/下一步
```

### `ReasoningResult` 关键字段

| 字段 | 含义 |
|---|---|
| `category` | 结论类别（import_error / test_failure / timeout / contract / …） |
| `hypotheses` | 假设列表：`hyp_id/claim/category/prior/posterior/support/contradict/rule_ids` |
| `minimal_diagnoses` | 最小诊断集（列表的列表，每项是能解释全部观测的假设集合） |
| `evidence_chain` | 可读证据链：`[ev1] --规则--> [h1] 文本` |
| `contradictions` | 被反驳的假设及矛盾证据 |
| `pending_checks` / `next_probe` | 未验证项与"下一步查什么"（含 EIG、可区分假设） |
| `confidence` / `rules_fired` / `trace` | 置信度、命中规则、推导轨迹 |

## 4. 真实效果（本机实测）

| 指标 | 结果 | 复现 |
|---|---|---|
| top-1 归因准确率 | **1.0（18/18，6 类场景 × 3 变体）** | `python bench/reason_bench.py --compact` |
| 延迟 | P50 **0.124ms** / P95 **0.341ms**（360 次采样） | 同上 |
| `dah bench --suite reason` | top1=1.0，P95=2.8ms（含冷启动） | `dah bench --suite reason` |
| 矛盾证据降权 | 1 支持 + 1 反驳 + 竞争假设 → 后验 **0.18**（<0.2） | `tests/test_reason_abduce.py` |
| ≥3 条支持 | 后验 **0.91**（≥0.8） | 同上 |
| 决策敏感度 | 二分找最小翻盘权重 Δ；`robust` = 全部 Δ≥0.2 且冠军未被支配 | `tests/test_reason_decide.py` |
| 规格评审 | 缺目标/验收/约束冲突/模糊词/不可测 → findings + score | `dah reason --spec SPEC.md` |

门禁失败时的真实输出示例（`data/projects/synth12/.dah/reason_L3.json`）：

```
# 推理报告（模式：failure；结论类别：导入失败）
置信度：0.996
1. [h1] 缺少模块 synth12.mod_01.mod_01（未安装或导入路径错误）（后验 0.996）
   支持：[ev1][ev2][ev3][ev10][ev11]；规则：py.import.module_missing、seed.diagnose_gate
## 最小诊断集
1. [h1]
## 下一步探针
- 动作：python -c "import synth12.mod_01.mod_01"（期望信息增益 0.009）
```

DSH 里同样可调：`mcp__dah__reason`（`engine="dah.reason"`，失败才 `fallback`，不冒充）。

## 5. 边界（诚实声明）

- **只做证据可达的推理**：证据不足返回 `unknown` + 低置信度 + 待验证项，不硬猜；
  内置规则目前覆盖 Python 失败 6 类 + 规划风险；新场景需要加规则（不是"自动学会"）。
- 规则是**人写的显式规则**（可审计），不是学习出来的；宁可漏报也不编造。
- `rank_options` 的权重/准则必须显式给出；没有准则时不会假装有胜者。
- `render_reasoning` 只做槽位组装，不生成新事实（单测校验引用 ⊆ 结果内 id）。
