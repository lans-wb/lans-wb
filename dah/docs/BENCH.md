# DAH 基准结果（BENCH v0.3）

> 最近实测：2026-11-18 23:05（本机，`dah bench` 生成 `data/bench/latest.json`；
> `scripts/acceptance_v02.py --full` 生成 `data/bench/acceptance_v02.json`）。
> 原则：只测真实实现路径，不 mock；每项有 target 与 ok 判定，回归时显式失败。

## 1. 环境

| 项 | 值 |
|---|---|
| 机器 | AMD RX 6900 XT 16GB / Intel i7-13700F / 32GB RAM（GPU 未参与） |
| OS | Windows 11 |
| Python | 3.12.3（`<slm2-root>\.venv`） |
| 外部依赖 | 无 LLM、无 API；guard/slm/pc sidecar 与 codebank 仅本地复用 |
| 全量测试 | **712 passed in 188s**（含三项目真实门禁、MCP 真子进程、真实 sidecar、模型模式） |
| 真实验收 | `run.bat accept --full`：pytest / MCP 握手(23 工具, 131ms) / 安装检查 / 推理 / 大项目 / v0.3 新能力 / 模型模式 / sidecar live / demo cleanroom **全 PASS（hard_ok=True，9/9）** |

## 2. 核心阶段性能（P95，毫秒；repeat=20~30）

| 阶段 | P95 | 目标 | 结论 |
|---|---|---|---|
| intent.detect（5KB 需求文本） | 1.67 ms | ≤5 ms | ✅ |
| patterns.parse_blueprint | 0.12 ms | ≤20 ms | ✅ |
| clarify.build_spec | 0.29 ms | ≤10 ms | ✅ |
| spec.to_markdown | 0.12 ms | ≤10 ms | ✅ |
| spec.from_markdown | 0.32 ms | ≤20 ms | ✅ |
| planner.plan_project（10 文件） | 0.18 ms | ≤30 ms | ✅ |
| patterns.generate_all（10 文件 / 21,740 字符） | 0.67 ms | ≤100 ms | ✅ |

> 核心 Agent 决策链（门控→澄清→规格→契约→计划→生成）总计 **毫秒级**；
> 端到端耗时大头是 guard 的 compile/pytest 子进程与 cleanroom 的一次性 venv（见 §6）。

## 3. 意图门控（60 条自建用例）

| 指标 | 值 | 目标 | 结论 |
|---|---|---|---|
| 意图类型准确率 | 1.00 | ≥0.90 | ✅ |
| clear/need-clarify 判定准确率 | 1.00 | ≥0.85 | ✅ |
| P95 延迟 | 0.08 ms | ≤5 ms | ✅ |

> 诚实说明：60 条用例由实现者编写（`bench/intent_cases.json`），100% 只代表规则覆盖自建分布；
> 真实用户请求的准确率需要外部标注集复核（后续工作）。

## 4. 确定性推理（`dah bench --suite reason`）

| 指标 | 值 | 目标 | 结论 |
|---|---|---|---|
| top-1 归因命中率（7 类失败文本） | **1.00** | ≥0.90 | ✅ |
| analyze P95（含冷启动） | 3.04 ms | ≤20 ms | ✅ |
| 引擎内部延迟（360 次采样，`bench/reason_bench.py`） | P50 0.124 / P95 0.341 ms | — | ✅ |
| 18 样例（6 场景 × 3 变体）top-1 | 1.00（18/18） | ≥0.90 | ✅ |

门禁失败时自动落盘 `.dah/reason_L<seq>.json`：假设后验排序 + 最小诊断集 + 证据链 +
待验证 + 下一步探针（EIG）。示例（synth12 L3）：h1 后验 0.996、最小诊断集 [h1]、探针 `python -c "import ..."`。

## 5. 大项目能力（`dah bench --suite bigproject` + 真实端到端）

| 规模 | 任务 | 层数 | 文件 | 并行宽度 | plan+validate+generate |
|---|---|---|---|---|---|
| 4 模块（bench） | 29 | 4 | 29 | 11 | 4.49 ms |
| 8 模块（bench） | 53 | 4 | 53 | 19 | **P95 4.22 ms** |
| 12 模块（stress） | 77 | 4 | 77 | 27 | 6.92 ms |
| 12 模块（真实交付，guard 门禁） | 77 | 4 | 77 | — | **17.7 s**（4 里程碑全 passed） |

| 大项目能力 | 实测 |
|---|---|
| 断点续传 | 全量 10.4s → 失败续传 3.8s（只重做 L3/L4）；已交付 `--resume` 0.009s 幂等返回 |
| 影响面（AST） | 120 文件项目 **127 ms**；受影响文件/符号/测试/循环依赖 + 建议任务 |
| 确定性重构 | rename 后 compileall 通过、旧名 AST 计数 0、journal 可回滚；歧义/冲突拒做 |
| 漂移检测 | spec/plan 变更拒绝续传；文件改动放行但提示先看影响面 |

## 6. 大项目端到端（真实交付，非 mock）

| 项目 | 类型 | 文件 | 里程碑 | cleanroom | 端到端耗时 | 独立复验 |
|---|---|---|---|---|---|---|
| expense-cli | crud-cli/json | 10 | L1–L4 全过 | passed | 13.4 s | pytest 13 passed；`--help` rc=0 |
| task-cli | crud-cli/json | 10 | L1–L4 全过 | passed | 13.1 s | pytest 14 passed；`--help` rc=0 |
| sales-report | data-report/csv | 9 | L1–L4 全过 | passed | 11.9 s | pytest 全绿；`--help` rc=0 |
| synth12 | crud-cli ×12 模块 | 77 | L1–L4 全过 | — | 17.7 s | 77 文件逐模块 import 通过 |
| http-api | http-json-api/sqlite | 11 | L1–L4 全过 | — | 15.1 s | 生成项目 pytest 28 passed；`main.py --selftest` rc=0（真实端口 urllib 自检） |
| http-api + Web UI | http-json-api/sqlite + 页面 | 14 | L1–L4 全过 | — | 16.4 s | 生成项目 pytest 32 passed；selftest 14 项含 ui_index/ui_css/ui_js/ui_static_404 |

- 里程碑内容（每层）：契约文件 → compileall → 集成 import → pytest → 入口冒烟；
- cleanroom：一次性 venv（不继承业务依赖）→ 离线自举 pytest → 跑测试 → import 入口 → 清理；
- 证据落盘：`data/demo/<project>/.dah/{contract.json,plan.json,gate_L*.json,reason_L*.json,REPORT.md,status.json}`；
- 生成代码无 TODO/FIXME/NotImplementedError（e2e 测试强制检查）。

## 7. 桥接性能（`dah bench --suite bridge`）

| 指标 | 值 | 目标 | 结论 |
|---|---|---|---|
| 可用 sidecar | 3（slm / guard / pc） | ≥1 | ✅ |
| server_status 探测 P95 | 0.08 ms | ≤100 ms | ✅ |
| MCP 热调用（fake echo） | P50 0.18 / P95 0.27 ms | <50 ms | ✅ |
| MCP 热调用（真实 slm ping） | P50 0.46 / P95 0.51 ms | <50 ms | ✅ |
| 真实 RAG 检索（含工具计算） | 11.3 ms（rag_status）/ 1.27 s（rag_search 首次） | — | ✅ |
| 联网研究 `research`（2 查询+抓 2 正文） | 3.9~6.4 s（受网络/抓取影响） | — | ✅ |
| 截图 | 5~9 ms（1920×1080, 106,942 bytes） | — | ✅ |

## 8. 上下文保真（60 轮合成项目对话）

| 策略 | 预算 | key_fact_recall | number_recall | decision_recall |
|---|---|---|---|---|
| naive_head（保留前 2000 字） | 2000 chars | 0.167 | 0.20 | 0.20 |
| naive_tail（保留后 2000 字） | 2000 chars | 0.150 | 0.10 | 0.10 |
| **dah_pack（结构化账本+分层打包）** | 2000 chars | **1.000** | **1.000** | **1.000** |

- transcript：12100 字符 → 打包 1860 字符（**6.05x 压缩**），关键事实 60 条全部命中；
- 事实口径：extracted 260 → candidates 105（去重后）→ included 64 + dropped 41 = 105；
- pack 延迟：260 条事实 median **0.98 ms**；FTS5 检索：10k 条事实中文子串最大中位 **1.61 ms**；
- 可复现：固定 seed，两次调用结果完全一致（不含耗时字段）。

## 9. MCP / DSH

| 项 | 结果 |
|---|---|
| MCP server 握手 | **23 工具 / 131 ms**（initialize + tools/list + tools/call：capability/design/think） |
| 官方 SDK（mcp 2.3.0） | 真子进程 stdio：initialize / tools/list(23) / tools/call 全通过 |
| DSH 挂载 | `mcp-dah` 已安装；DSH 会话真实调用 `mcp__dah__capability` / `mcp__dah__reason` 成功 |
| 安装脚本 | 幂等；`install → remove` 字节级还原；`--check` 真跑子进程校验（exit 0） |

## 10. v0.3 新能力基准

| 能力 | 实测 | 说明 |
|---|---|---|
| `think` 转写（失败归因 8 步） | P50 **0.047 ms** / P95 **0.052 ms** | 只做字段转写，不生成文本 |
| `design.recommend`（含 88/192/74/119 候选打分） | P50 **3.19 ms** / P95 **3.52 ms** | 直读离线 index.json，缓存后 load 0.7ms |
| `design` CSS 变量 | `:root { --bg…--font-heading }` | 9 个 palette token + 字体/圆角/间距 |
| Web UI 生成（14 文件 / 65KB） | P50 **7.53 ms** / P95 **7.88 ms** | 含设计 tokens 适配 + fallback |
| `reflection.extract_lesson` | P50 **0.56 ms** / P95 **0.65 ms** | 签名归一化 + 根因 + 真实 fix 动作 |
| `reflection.recall` | P50 **0.015 ms** / P95 **0.018 ms** | SQLite 索引 + 稳定打分 |
| `reflection.run_probes`（77 文件工程） | P50 **12.4 ms** / P95 **12.5 ms** | pathlib+re 只读检查 |
| 反思回放（真实 synth12 失败现场） | 旧工程 **24 处命中** / 修复后新工程 **0 命中** | probe 防误报：禁止 import 自身包 → 精确 `from .mod_N` 规则 |
| 视觉评审（1440×1100 截图，本地 VLM） | **≈31 s**（含模型加载/推理） | 输出中文布局/对比度/组件级 findings；无模型时 ok=false |
| 视觉闭环 | 评审发现 4 类问题 → 模板修复 → 复评：对齐/语义/对比度/层级均通过 | `data/demo/ui_demo.png` → `ui_demo_fixed.png` |

## 11. v0.4 模型模式（OpenAI 兼容 gateway）

| 能力 | 实测 | 说明 |
|---|---|---|
| `dah.gateway --probe`（自起端口自测） | **exit 0**：health/models/stream 全 true，SSE 14 events、finish_reason=stop、[DONE] | 每次验收跑，不依赖外部服务 |
| `/v1/models` | P50 **0.70 ms** / P95 **11.8 ms** | 两个模型 `dah-core` / `dah-core-brief` |
| 完整回答（失败归因，含 7 步思考） | P50 **≈1.3 ms** / 首次 12~28 ms | 路由 + reason_bundle + 模板组装；不调 LLM |
| 完整回答（规格/设计类） | P50 **12~15 ms** | spec/planner/design 规则链更长 |
| 首字延迟（`dah-core` 首个 SSE 事件） | P50 **≈1.2 ms** | 本地 loopback |
| 并发吞吐（capability，4 workers，40 请求） | **≈1340 req/s** | 纯本地规则，无模型推理 |
| DSH 真端到端（headless 官方 CLI） | **ok=true**：DSH exit 0、**1.14 s**、gateway 请求 0→2、thinking 1 条、text 1 条 | `data/bench/model_e2e.json`；真实 DSH 拉起 agent → 选中 `dah-core` → SSE 返回 7 步思考 + 失败归因 |
| provider 安装器 | `--check` 全绿（6/6）；install→remove 后真实 profile **sha256 字节一致** | `scripts/install_model.py`；改前备份 |

### 11.1 v0.4.1：title 误命中修复 + 知识路由（接 SLM RAG）

| 能力 | 实测 | 说明 |
|---|---|---|
| 真实 DSH 形态回放：普通提问 | route=**default**，答案 480 字，**不再复读用户输入** | system 用真实 13,699 字会话系统提示（含 `title/tags/...`） |
| 真实 DSH 标题请求 | route=**title**，标题 `你能干什么`（5 字，取自 JSON 人类消息） | 旧实现返回 `Generate the session title fr…` |
| 注入消息识别 | `[model changed: …]`、`Time sampled while preparing turn …` 均被跳过，取真实提问 | `protocol.is_injected_user_text` 新增前缀 |
| 知识路由：本地 RAG 命中 | **0.36 s**，3 条 T0 证据（citation + 原文摘录 + 位置） | 问「大项目完成能力失败点审计报告里有哪些内容？」 |
| 知识路由：本地无相关证据 → 联网 | **0.4~2.8 s**，2~4 条线索（标题/URL/摘要，标 T3 未验证） | 问「Python 的 GIL 是什么？」 |
| 知识路由相关性过滤 | 问「确定性有限自动机」时 RAG 返回 8 条，**保留 0 条**（无关文档被挡住） | 中文最长公共子串≥4 或英文术语覆盖≥min(2,术语数) |
| 全量回归 | **712 passed**（gateway 44 个，含 13 个新增回归/知识用例） | `pytest -q` |

### 11.2 v0.5 工具组（2 工具 / 单块结果 / 预算受限）

来源：`data/bench/token_audit.json`（18,525 B）与 `data/bench/toolgroup.json`（36,482 B），
生成于 2026-11-21T10:52:15，`dah` 0.5.0；token 口径 `est_tokens = cjk*1 + 非cjk/3.6`
（**同口径对比有效，不是真实分词器计数**）。

**① schema 常驻成本**

| 形态 | 工具数 | schema chars | est tokens |
|---|---|---|---|
| full `dah.mcp_server` | 23 | 12,590 | 4,510 |
| group `dah.toolgroup` | 2 | 1,045 | **399** |
| 差 | -21 | -11,545 | **-4,111（-91.2%）** |

断言口径 `json.dumps(tool_specs())` ≤1,400 chars 且 ≤400 est tokens：实测 1,045 / 399，`tokens_over_by=0`，
**余量只剩 1 token**（新增 action 前必须先压描述，测试会挡住超预算）。

**② 单次调用输出**（full 两块合计 vs group 单块，est tokens）

| 调用 | full | group | 变化 |
|---|---|---|---|
| `capability` | 2,990 | 268 | -91.0% |
| `help`（full 侧无此工具，按 schema 成本计） | 4,510 | 190 | -95.8% |
| `diagnose` | 988 | 162 | -83.6% |
| `reason(decision)` | 717 | 102 | -85.8% |
| `design` | 736 | 164 | -77.7% |
| `bigproject(scale)` | 2,830 | 100 | -96.5% |
| `recall`（反向） | 23 | 85 | **+62** |
| `context(stats)`（反向） | 86 | 109 | **+23** |
| **7 个有等价工具的调用合计** | **8,370** | **990** | **-88.2%** |

group 单次中位 135.5 / 最大 268；full 单次最大 4,510。全 8 次（含 `help` 与两条反向项）
12,880 → 1,180（-90.8%）。反向项成因：极短结果会被 header/结论/下一步/`log` 的固定开销放大，
所以"省 token"是整体结论，**不是逐调用都省**。

**③ 投影（schema + N 次调用）**

| 调用次数 | full | group | 省 |
|---|---|---|---|
| 1 | 5,706 | 540 | 5,165（-90.5%） |
| 10 | 16,467 | 1,813 | 14,654（-89.0%） |
| 50 | 64,295 | 7,469 | 56,826（-88.4%） |

**④ 行为基准（33 任务 / 16 action 全覆盖；offline 禁网禁 sidecar）**

| 指标 | 结果 |
|---|---|
| action 覆盖 | **16 / 16（100%）**，0 缺失 |
| 通过 | 33/33（100%）；`ok_rate` 23/23；降级诚实 10/10；路由正确 31/31 |
| 输出 tokens | 中位 **116** / 最大 **586** / 合计 4,937；超预算 **0** |
| 延迟 | p50 **2.8 ms** / p95 **14.1 ms** / max **101.6 ms** |
| 格式 | 单块文本 ✅、无 `structuredContent` ✅ |
| 确定性 | 连跑 2 轮 action/ok 与正文一致（`bridge_status` 因 sidecar 缓存影响证据文案被排除） |
| 真 sidecar | `--real-sidecars` 同样 **33/33** |

**⑤ 一键交付 e2e（`action=deliver`）**：**16.9 s**、计划 **41 任务 / 4 层**、**4 个 milestone 门禁全过**、
返回 envelope **195 est tokens**；工作区 `data/bench/toolgroup_e2e/todo_cli`，独立复验
**43 个 pytest 通过**、`python main.py --help` 正常。

**⑥ 测试**：`tests/test_toolgroup.py` **60 passed**（exit 0，连跑 2 次一致）；
全量 `pytest tests`：**772 passed / 0 failed / 0 skipped**（**127.1 s**，exit 0；JUnit `data/bench/junit.xml` 计数）。

### 11.3 v0.6.0 工具组（19 action：新增 code / calc / learn + context 重建）

来源：schema 由我按 `json.dumps(build_server().tool_specs(), ensure_ascii=False)` + `dah.toolgroup.est_tokens`
复测（2026-11-21），与 `data/bench/token_audit_v2.json` 的 `budget_check` 一致；测试计数由 `pytest --collect-only`
逐文件复测，全量取 JUnit `data/bench/junit_v2_final.xml`；19 action / 路由 / 延迟 / 确定性取
`data/bench/toolgroup_v2.json`（`generated_at=2026-11-21T12:36:46`，`toolgroup_version: 0.6.0`）。
**快照**：`dah/toolgroup.py` **95,746 B**，sha256[:16]=`c1a3ceafa58536ed`，测量前后 hash 一致
（`data/bench/toolgroup_v2.json` 的 `env.toolgroup_snapshot` 记录同一值，`generated_at=2026-11-21T12:36:46`）。
相对上一快照 `7831c884`（92,743 B）有两处**用户可见行为变更**——`code` 从任务文本自动定位路径、`explain` 复杂度改可读格式——
**所有测量数值未变**（下表逐项复核过）。

**① schema 成本（2 工具 / 19 action）**

| 形态 | 工具数 | action | chars | est tokens |
|---|---|---|---|---|
| full `dah.mcp_server` | 23 | — | 12,590 | 4,510 |
| group v0.5（历史） | 2 | 16 | 1,045 | 399 |
| **group v0.6** | 2 | **19** | **1,009** | **363** |
| v0.6 相对 full | -21 | — | -11,581 | **-4,147（-92.0%）** |

断言口径 `json.dumps(tool_specs())` ≤1,400 chars 且 ≤400 est tokens：实测 **1,009 / 363**，`tokens_over_by=0`
（**余量 37 tokens**）。action 多 3 个而 schema 反而小 36 tokens —— 描述压缩的收益大于新增 action 的成本。

**② 19 action 覆盖**

`help` `deliver` `verify` `diagnose` `reason` `think` `research` `spec` `design` `vision` `computer` `recall`
`context` `bigproject` `code` `calc` `learn` `capability` `bridge`。v0.6 新增：`code`（map/read/explain/search/
write/patch/test/run 共 8 sub）、`calc`（单条 + 批量）、`learn`（capture/search/stats/index/govern/prune 共 6 sub）、
`context` 增加 `build`/`resume`/`boost` 三个子命令。

**③ 测试计数（v0.6.0 最终值）**

| 测试文件 | 用例数 |
|---|---|
| `tests/test_toolgroup.py` | 60 |
| `tests/test_toolgroup_v2.py` | 77 |
| `tests/test_calc.py` | 49 |
| `tests/test_codeops.py` | 27 |
| `tests/test_ctxbuild.py` | 36 |
| `tests/test_experag.py` | 26 |

全量：**987 passed / 0 failed / 0 skipped / 193.7 s**（`data/bench/junit_v2_final.xml`，exit 0）。
注：本节 987 是 **v0.6.0 最终基线**；§1 环境表里的 712 passed 是 v0.4.1 时点数据。

**④ 单次调用（19 action 全部实测，`data/bench/toolgroup_v2.json`，快照 sha16=`c1a3ceaf`）**

| 指标 | v0.6 实测 |
|---|---|
| 覆盖 / 通过 | **19 / 19** 全部实测、19/19 通过、`failed: []` |
| 输出 tokens | median **110** / p95 **245** / max **259** / min **76** / 合计 **2,508**；超预算 **0** |
| 格式 | **19/19 单块文本**、**19/19 无 `structuredContent`** |

| action | tokens | action | tokens | action | tokens |
|---|---|---|---|---|---|
| `capability` | 259 | `diagnose` | 153 | `verify` | 95 |
| `think` | 245 | `computer` | 129 | `context` | 93 |
| `help` | 180 | **`code`** | **123** | `reason` | 92 |
| `research` | 174 | `deliver` | 110 | `bigproject` | 90 |
| `spec` | 172 | `vision` | 105 | **`learn`** | **81** |
| `design` | 154 | **`calc`** | **97** | `bridge` | 80 |
| | | | | `recall` | 76 |

**⑤ 投影（工具表 + N 次调用，group vs full）**

| 调用次数 | group | full | 省 |
|---|---|---|---|
| 1 | **495** | 5,425 | 4,930（**90.9%**） |
| 10 | **1,683** | 13,659 | 11,976（**87.7%**） |
| 50 | **6,963** | 50,255 | 43,292（**86.1%**） |

每次输出均值：group **132.0**（19 action）/ full **914.9**（11 个可映射 action）。
紧凑序列化（线上 wire 口径）：group **937 chars / 343 tokens**，full **11,804 / 4,292**，省 **3,949 tokens（92.0%）**。
11 个有等价工具的 action 直接对账：**10,064 → 1,509（-85.0%）**，中位 **717 → 95**。

**⑥ 路由与延迟**

| 项 | v0.6 实测 |
|---|---|
| 路由 top-1 | **26 / 26**，miss 0 |
| 边界路由 | 3 条：歧义 **2/3** → `code`、无法路由 **1/3** → `help`；**自动补上下文 3/3 生效**（无匹配经验时不补） |
| 热态延迟 | **三次实测范围（单机单进程）**：p50 **2.7–3.4 ms** / p95 **6.0–8.0 ms** / max **7.6–8.4 ms** |
| 冷态首调 | 三次实测：`learn` **1,474 / 2,500 / 2,472 ms**（建 FTS 索引）、`recall` 342 / 490 / 463 ms、`verify` 106–111 ms |
| 新 action 热态（×5 中位，三次） | `code(map)` 2.8–2.9 / `code(explain)` 3.4–3.9 / `calc` 2.1–2.2 / `learn(search)` 2.9–3.3 / **`context(boost)` 6.8–9.3 ms（最慢热路径）** |
| 确定性 | action/ok 一致、路由一致、**去噪正文 sha256 一致**；唯一排除 `research`（失败后 90 s 进程内冷却） |
| 降级诚实 | 无 sidecar 时 `research`/`vision`/`computer` **3/3** 返回 `ok=false` 并标 degraded |

**⑦ 风险与未验证**

- `research` 失败后有 **90 s 进程内冷却**，同进程重试不会立即恢复（也是它被排除在正文一致性比对外的原因）。
- `learn` **冷启动 1.5–2.5 s**（三次实测 1,474 / 2,500 / 2,472 ms）：DSH 短超时可能判超时，首次使用建议先 warmup
  （例如先 `learn sub=stats` 触发建库）。
- **`context(boost)` 6.8–9.3 ms 是 19 个 action 里最慢的热路径**（三次实测；只在路由失败/歧义兜底时出现）。
- `est_tokens` 是字符估算（`cjk*1 + 非cjk/3.6`），不是真实分词器；只保证同口径可比。
- bench fixture 是**最小合成工作区 + 空隔离库**，`recall`/`learn`/`context` 输出偏小 → 上面的 tokens 是**保守值**。
- **未跑 `--real-sidecars`**（本轮 offline 禁网禁 sidecar），`research`/`vision`/`computer` 的真实联网/模型行为未测。
- 以上数字只对快照 **`c1a3ceaf`**（`dah/toolgroup.py` **95,746 B**，测量前后 hash 一致）有效；
  改代码需重跑 `python scripts/bench_toolgroup_v2.py --json`。

**口径提醒（别混比）**：v0.5（§11.2）是"33 任务跑一轮"；v0.6 是"19 action × 3 次重复 + 26 条路由 + 边界用例"，
per-call 统计口径不同，只能看趋势（中位 136 → 110、p95 延迟 14.1 → 6.0~8.0 ms）。
另外 full 侧每次调用均值只代表那 11 个 action 的子集——`deliver` 会真跑构建、`research/vision/computer` 依赖 sidecar、
`code/calc/learn` 在 full 里**没有等价工具**，都不计入。

### 11.4 v0.7.0 工具组（20 action：新增 `decode` 解包/解码/二进制取证）

来源：`data/bench/token_audit_v2.json`、`data/bench/toolgroup_v2.json`（均 `generated_at=2026-11-21T19:04:48`）、
`data/bench/forensic.json`、`data/bench/trigger.json`（18:58:05）。
**快照**：`dah/toolgroup.py` **137,072 B** / sha256[:16]=`6896ed78da42a87e`；
`dah/forensic.py` **124,170 B** / `6d1450a54b18f700`（bench JSON 的 `env.toolgroup_snapshot` 记录同值）。

**① schema（2 工具 / 20 action）**

| 形态 | 工具数 | action | chars | est tokens |
|---|---|---|---|---|
| full `dah.mcp_server` | 23 | — | 12,590 | 4,510 |
| group v0.6（历史） | 2 | 19 | 1,009 | 363 |
| **group v0.7** | 2 | **20** | **1,057** | **387** |
| v0.7 相对 full | -21 | — | -11,533 | **-4,123（91.4%）** |

断言口径 ≤1,400 chars / ≤400 est tokens：实测 **1,057 / 387**，两项都过，**余量 +13 tokens**。
紧凑 wire 口径：group **984 chars / 366 tokens**（full 11,804 / 4,292），省 **3,926（91.5%）**。
v0.7 比 v0.6 多 **+24 tokens**（363 → 387）：多一个 `decode` 的 enum 值 + 参数描述，仍远低于 400 上限。

**② 20 action 各调用一次（全部实测）**

| 指标 | v0.7 实测 |
|---|---|
| 覆盖 / 成功 | **20 / 20**；`failed: []`（`deliver` 故意缺 `task`；`research`/`vision`/`computer` 无 sidecar → 3/3 诚实降级 `ok=false`） |
| 输出 tokens | 中位 **116.5** / p95 **245** / max **259** / min **76** / 合计 **2,661**；超预算 **0** |
| 格式 | 单块 **20/20**、无 `structuredContent` **20/20**、格式合规 **20/20** |

| action | tokens | action | tokens | action | tokens |
|---|---|---|---|---|---|
| `capability` | 259 | `computer` | 129 | `verify` | 95 |
| `think` | 245 | `deliver` | 110 | `context` | 93 |
| `help` | 180 | `vision` | 105 | `reason` | 92 |
| `research` | 174 | `code` | 123 | `bigproject` | 90 |
| `spec` | 172 | `calc` | 97 | `learn` | 81 |
| `design` | 154 | **`decode`** | **153** | `bridge` | 80 |
| `diagnose` | 153 | | | `recall` | 76 |

**③ 投影（1/10/50 次请求）**

| 次数 | group | full | 省 |
|---|---|---|---|
| 1 | **520** | 5,425 | 4,905（**90.4%**） |
| 10 | **1,718** | 13,659 | 11,941（**87.4%**） |
| 50 | **7,042** | 50,255 | 43,213（**86.0%**） |

平均每次：group **133.1**（20 action）vs full **914.9**（11 个可映射 action）；
11 个等价 action 对账 **10,064 → 1,509（−85.0%）**，中位 **717 → 95**。

**④ 路由与触发**

| 项 | v0.7 实测 |
|---|---|
| 路由 top-1 | **31 / 31（100%）**，miss 0、歧义 0、无法路由 0（新增 5 条 decode 说法：乱码/解包/裸 base64/格式未知/什么壳） |
| 独立触发基准 | **46 / 46（1.0000）**，阈值 0.93，`scripts/bench_trigger.py` exit 0；strict 口径同样 1.0000 |
| 确定性 | action ok 2 轮一致、路由一致、**归一化正文逐字一致**（原始文本含延迟/token 数，必然不同） |

**⑤ 延迟（单机单进程）**

| 项 | v0.7 实测 |
|---|---|
| 热态（3 轮 × 每 action 3 次） | p50 **3.2 ms** / p95 **6.4 ms** / max **7.4 ms** |
| 逐条 p50（ms） | `help` 2.2 / `deliver` 2.0 / `verify` 7.4 / `diagnose` 2.7 / `reason` 2.5 / `think` 2.6 / `research` 2.5 / `spec` 2.6 / `design` 6.4 / `vision` 2.7 / `computer` 5.3 / `recall` 5.0 / `context` 5.1 / `bigproject` 4.8 / `code` 3.9 / `calc` 3.0 / **`decode` 3.4** / `learn` 4.1 / `capability` 3.2 / `bridge` 3.1 |
| 冷态首调（ms） | `learn` **2,551.8**、`recall` 511.3、`verify` 108.6、`diagnose` 24.8、`research` 16.4、`bigproject` 14.4、`design` 14.0、`spec` 10.8、**`decode` 5.4**、`capability` 4.4、`context` 3.8、`code` 3.7、`help` 2.8、`calc` 2.1、`reason` 1.9、`computer` 1.7、`vision` 1.6、`bridge` 1.6、`think` 1.4、`deliver` 1.2 |
| 微基准（×5 中位） | `code(map)` 2.8 ms / 123 tok、`code(explain)` 3.4 ms / 162 tok、`calc` 2.5 ms / 97 tok、`learn(search)` 3.1 ms / 107 tok、**`context(boost)` 7.6 ms** / 145 tok |

**⑥ decode 专项基准**（`scripts/bench_forensic.py`，63 个**合成**样本，exit 0）

| 指标 | v0.7 实测 |
|---|---|
| accuracy | **63 / 63 = 1.0000**，崩溃 **0** |
| tokens | 中位 **11** / p95 **28** / max **54**（合计 921） |
| 延迟 | p50 **0.0 ms** / p95 **2.6 ms** / max **6.133 ms** |

**⑦ 三个新机制的验证结果**

- **`_cross_hint`**：显式传了别的 action 但文本强信号（≥3 分）指向 `decode`/`calc`/`code`/`diagnose` 时，
  `关键：` **最前面**多一行 `提示：…`；因为预算是从尾部砍关键行的，放在最前面才不会被裁掉（这是 v0.7 修的一个真 bug）。
  **只提示、不改变行为**——结果仍是调用方指定的 action。
- **decode 自动沉淀**：`decode` 真解出内容 / `archive extract` 真写盘时写一条 `task_type="decode"` 的经验；
  失败或无内容不写。`DAH_AUTOCAPTURE=0` 与测试临时目录均跳过。
- **技巧库落库**：`learn sub=index` / `decode sub=technique seed=true` 把 `forensic.TECHNIQUES` **40 条**
  以 `kind=technique`（`doc_id=tech-<id>`）**幂等**写入 experag（重复执行不重复插入）。

**⑧ 为什么 20 action 反而更省（不是玄学）**

schema 的注入成本**只算一次**（387 tokens 常驻），而**单次调用成本才是主项**：
多一个 action 只是在真的用到它时多一次 ~153 tokens 的按需调用，**不用它时成本为 0**。
所以"20 个 action"和"省 token"不冲突——真正决定账单的是「每次调用的输出块」与「工具表是否臃肿」，
这也是工具组从 v0.5（16 action / 399 tok）走到 v0.7（20 action / 387 tok）反而更小的原因：描述压得比 action 增得快。

**⑨ 测试**：`tests/test_forensic.py` **50 passed（5.86 s）**、`tests/test_decode_toolgroup.py` **80 passed（7.48 s）**、
`tests/test_experag.py` **32 passed（1.60 s）**——合计 **162**，零写入真实 `data/`（before/after 快照一致）。
全量套件数字见 README。

**⑩ 风险与未验证**（完整版见 [TOOLGROUP.md](TOOLGROUP.md) §12）：
`decode_auto` 束搜索深度 6 可能漏罕见编码/选次优链；PE/ELF 加壳判断是启发式（未识别 ≠ 没加壳）；
嵌套包按文件名校验不读魔数；加密 ZIP 只识别不解密、RAR/7z 不解包；
63 例 bench 全是**合成样本**，acc 1.0000 只代表合成分布。

### 11.5 v1.0 kit 基准（11 家族 / 92 子命令 / 31 action）

> **v1.2 增量**（2026-11-22 复跑 `scripts/bench_kit.py`，exit 0）：11 家族仍是 **92** 个子命令，
> 但老 action 新增了 9 个子命令（`decode` +6 ELF、`code` +`apply`/`lint`、`context` +`round`），
> 全库子命令 **92 → 101**；**常驻 schema 不变**（1,136 字符 / 399 tokens / 31 action，新能力挂在已有 action 下）。
> 复跑实测：`calls=92`、`ok_rate=1.0`、`crashes=0`、tokens 中位 **78.5** / p95 **150.0**、
> 热延迟 p95 **29.03 ms**、`enum=31`、exit 0（下表为 v1.0 首次基准，数字量级一致）。

> **2026-11-22 08:50 联网搜索质量专项（`scripts/bench_web_search.py`，12 条真实技术问题）**
>
> 这一轮最重要的一条结论不是"指标涨了"，而是**之前的基准测错了对象**：
> 它调 `websearch.search()`（只走 SearXNG 的老函数），而模型真正调到的是
> `net sub=search → dah/kit/netops.py → search_all()`（SearXNG + 官方 API 三路融合）。
> 于是基准长期在给一个用户碰不到的路径打分，API 侧的改进在里面完全看不见。
> 修正为测发布路径后，同一批用例：
>
> | 指标 | baseline（整句丢给 SearXNG） | 修正前 pro（测错函数） | 修正后 pro（真实路径） |
> |---|---|---|---|
> | hit@3 | 58.3% | 75.0% | **91.7%** |
> | hit@5 | 75.0% | 75.0% | **100.0%** |
> | MRR | 0.583 | 0.639 | **0.85** |
> | 耗时中位 | ~160 ms | ~985 ms | ~3 ms（命中缓存）／冷启 700~900 ms |
>
> 修掉的四个真问题（每个都有失败用例支撑）：
> 1. **基准尺子错**：`score()` 只拿 host 比锚点，而某用例锚点是 `github.com/indygreg`（域名+路径），
>    `"github.com/indygreg" in "github.com"` 恒为 False —— 无论搜得多准都判不过。
>    改为按**完整 URL** 匹配后，hit@5 立刻从 91.7% 变 100%。
> 2. **官方 API 超时被当成"这个源没有答案"**：`rust borrow checker lifetime error` 那次 `se`（StackOverflow）
>    超时，最好的答案源整个消失，docs.rs 的无关包页（polonius-the-crab / mimas）顶到 top1-3。
>    改为网络类失败**重试 3 次**（线性退避 ≤0.75s，并行源几乎不增加总时延）。
> 3. **crates 路由污染**：`borrow`/`lifetime` 命中 `_SIG_RUST` 就去查 crates.io，但那是**语言概念**问题。
>    现在只有出现「挑库/选型」信号（library / crate for / 选型 / 哪个库…）才查 crates。
> 4. **一手文档打不过二手教程**：`AUTHORITY_BOOST = 0.22`（抵消 low-cov 惩罚）+ `SITE_DECAY = 0.06`
>    （同站第 2、3 条依次降权），并把**排序分与展示分分离**——展示分封顶 1.0，排序用不封顶分，
>    否则加分后一堆并列、只能按域名字典序破平，`developer.mozilla.org < react.dev` 会让 MDN 教程压住官方站。
>
> 已知未达标（诚实记录，不是已解决）：`zstd python compress stream_reader example` 的 hit@3 仍未命中
> （`github.com/indygreg/python-zstandard` 稳定出现在第 5）；以及 `react useEffect cleanup function`
> 的头名仍是 MDN 教程页而非 `react.dev` 的 useEffect 文档——根因是**低覆盖率结果仍能拿高分**
> （MDN 页 title 不含查询词、coverage≈0.25，却因"域名先验 + 引擎位置 1.0"拿到满分）。
> 正确修法是把 coverage 结构化地纳入打分，属于排序层结构改动，留作下一轮，不在此处靠调参硬凑。

> **2026-11-22 09:20 搜索第二轮（coverage 进打分 + PyPI 引擎 + 按源内名次归一）**
>
> 上一轮留下的三条「未达标」这轮全部处理，并**把用例从 12 条扩到 24 条**（新增 12 条留出集）。
> 扩用例的原因：前 12 条我都调过参，只看它们等于自己给自己判分。
>
> | 指标（24 条） | baseline | 本轮 |
> |---|---|---|
> | hit@3 | 66.7% | **100.0%** |
> | hit@5 | 75.0% | **100.0%** |
> | MRR | 0.576 | **0.958** |
> | 冷启动耗时中位 | 164 ms | ~1.25 s／缓存命中 ~3 ms |
>
> 四处结构修复（都不是调参）：
> 1. **相关性进 API 打分**：`_api_score` 原来只有「源权重 × 源内名次 × 源自带质量」，
>    完全不看这条结果是否在讲用户问的东西 —— MDN 把自己排第一的「Accessibility in React」
>    直接送成满分 1.0 并占住头名，而它标题里只有 `react` 命中。
>    现在乘 `API_RELEVANCE_FLOOR + (1-FLOOR) × coverage`（FLOOR=0.70，实测折中）。
> 2. **按源内名次归一**（这条影响最大）：原来用跨源全局下标算名次，
>    PyPI 只回 1 条（在 PyPI 自己那里是第 1 名）却被算成「全体第 6 名」，综合分 0.33，正确包主页排到第 10。
>    改成每个源各自归一后，`zstd` 那条的包主页直接排第 1。
> 3. **GitHub 标题带 owner/repo**：issue 标题常常不含库名（「Feature request: allow decompress…」），
>    相关性算不出来就被低相关页面压下去；带上 `indygreg/python-zstandard` 后既能算相关性、也更好认。
> 4. **官方文档知识库扩表**：`_TECH_DOCS` 从 30 条扩到 60+（webpack/vite/k8s/redis/mongo/grpc/go/kotlin/swift…）。
>    这是本轮唯一一处**先看到留出集失败再补**的改动（`webpack code splitting` 被融合掉出前五），
>    所以严格说这批用例已不再是干净留出集 —— 补的是通用知识库而不是单条用例 hack，但口径要如实写明。
>
> 仍未解决的诚实项：`typescript generic constraint extends keyof` 这类查询的官方页进了前 5 但没进前 3；
> 以及 24 条用的是「域名命中」判分，不含「是否真的回答问题」的人工判断 —— 指标好不等于答案好。
>
> **端到端抓出的两个"只跑基准发现不了"的缺陷（都是延迟/稳定性，不是排序）：**
> 1. **PyPI 源把单次搜索拖到 21 秒**。真因是 PyPI 完整 JSON 含全部 release 历史，常超过
>    引擎的 `MAX_BYTES`(600KB) 被截断 → 截断的 JSON 解析必失败 → 回退到慢镜像重试。
>    改成**只读响应前 160KB 并从 `info` 块正则取 name/version/summary**（`info` 是 JSON 第一个块），
>    并且整源加 2.5s 墙钟预算、只查 1 个候选包名：实测 **12s → 180~211ms，3/3 稳定命中**。
> 2. **镜像顺序原来排错了**：实测 ustc 的 JSON 路径已失效（直接 HTTPError，每次白等 1s 多），
>    tuna 稳定 97~106ms，pypi.org 时快时慢（785ms~7.3s）。改成 tuna 优先，并把版本标注为
>    「镜像版本（最新以 pypi.org 为准）」—— tuna 版本滞后官方，不能冒充最新。
> 3. 顺带把 MDN 权重从 1.0 降到 0.86：问 webpack/TypeScript 这类**框架用法**时，
>    MDN 自己的搜索会返回 glossary/概览页（实测头名是「extends」「Code splitting 词汇表」），
>    拿 1.0 权重会压住 webpack.js.org / typescriptlang.org。



> **2026-11-22 00:20 复跑（本次唯一变动：`net` 新增第 8 个子命令 `search`，联网检索三路融合）**：
> 92 次调用（计分 **89** + 预期失败 **3**）、ok **89/89 = 1.0000**、crashes **0**、
> tokens 中位 **78.5** / p95 **150.0** / max **432.0** / 合计 8,454、延迟 p50 **3.51 ms** / p95 **26.54 ms**、
> 超预算 **0**、schema **1,136 / 399**（紧凑 1,052 / 375，与加子命令前完全一致——子命令不进常驻 schema）。
> `net` = 8/8（新增 `search` 用本地假 SearXNG 端点 + `apis=false` 跑，不依赖真实 Bing，也不烧 API 配额）。
> 下面 ①②③ 是 20:26 归档那次的原始值，保留用于对照；两次差异均在文中抖动范围内。

来源：`data/bench/kit.json`（`generated_at=2026-11-21T20:26:46`）+ `data/bench/kit_stdout.txt`，
由 `scripts/bench_kit.py` 产出；集成方式 `toolgroup.dispatch`（不是只测家族模块，**走真实工具组入口**）。
**快照**：`dah/toolgroup.py` **146,033 B** / sha256[:16]=`39f73dec9c38db13`（`dah/kit/` 17 个模块，内核
`spec.py` 17,482 B / `result.py` 12,849 B / `safety.py` 16,206 B / `proc.py` 6,670 B / `optdep.py` 4,988 B）。
> 同一份代码连跑多次，**时延类**指标会有 ±0.5 ms 抖动（`net`/`sys` 受本机 mock server 与进程枚举影响更大），
> token 类指标抖动 ≤±3（结论里含实时数值，如可用内存）。下表是归档那一次的原始值，复跑不必逐位相同。

**① schema 双口径（31 action / 2 工具）**

| 口径 | chars | est_tokens | 预算 | 结论 |
|---|---|---|---|---|
| 默认分隔符 `json.dumps(..., ensure_ascii=False)` | **1,136** | **399** | ≤1,400 / ≤400 | 双项达标（token 余量 1） |
| 紧凑 `separators=(",",":")` | 1,052 | 375 | — | 线上 wire 口径 |
| enum 一致性 | — | — | 31/31 | `enum == ACTIONS` 完全一致 |

**② 汇总（91 次调用全跑；加 `net.search` 后为 92 次）**

| 指标 | 实测 | 门槛 | 结论 |
|---|---|---|---|
| 调用数 | 91（计分 **88** + 预期失败 **3**） | — | 11/11 家族就绪、缺失 0 |
| ok 率 | **88/88 = 1.0000**（预期失败不计入分母） | ≥0.90 | ✅ |
| 失败 / 崩溃 | `fail: []`、**crashes 0** | crashes 0 | ✅ |
| tokens | 中位 **78.0** / p95 **157.0** / max **432.0** / 合计 8,302 | p95 ≤400 | ✅ |
| 延迟 | p50 **3.53 ms** / p95 **20.12 ms** / max **308.07 ms** | p95 ≤2000 ms | ✅ |
| 超预算 | **0** 条 | 0 | ✅ |
| 退出码 | **0** | 0 | ✅ |

> **schema 改动后复跑（2026-11-21 21:2x，`dah` 描述改「决策优先」后）**：91 次调用、ok **88/88**、crashes **0**、
> tokens 中位 **82** / p95 **159** / max **436**、延迟 p50 **2.33 ms** / p95 **21.97 ms**、超预算 **0**、
> schema **1,136 / 399**（紧凑 1,052 / 375）、enum 31/31、路由 **43/43 = 100%**、工具组 31/31 = 100%。
> 与归档那次的差异都在上文抖动范围内（token 中位 78↔82 属结论含实时数值，如可用内存/临时路径长度）。

**3 条「预期失败」是设计内的诚实失败**（本机 `PIL` 是残包 → 走诚实降级，不是缺陷）：
`media.exif`（合成 JPEG 无 APP1）、`media.resize`、`media.crop`。

> 复跑时把原先 9 条豁免里的 6 条**挪回分母并全部通过**（`net.download`/`sys.exec`/`sys.clip`/`media.convert`/`doc.pdf`/`doc.convert`）——
> 豁免只留给"环境确实不支持"的能力，能过的必须计入分母。

**③ 每家族一行（subs / 成功 / p50 / tokens 中位 / max）**

| 家族 | subs | ok | 预期失败 | p50 | tokens 中位 | tokens max |
|---|---|---|---|---|---|---|
| `file` | 16 | 16/16 | 0 | 6.05 ms | 127.0 | 432.0 |
| `text` | 10 | 10/10 | 0 | 2.79 ms | 79.0 | 148.0 |
| `data` | 9 | 9/9 | 0 | 3.73 ms | 65.0 | 81.0 |
| `net` | 7 | 7/7 | 0 | 3.82 ms | 119.0 | 157.0 |
| `sys` | 9 | 9/9 | 0 | 15.57 ms | 113.0 | 141.0 |
| `time` | 7 | 7/7 | 0 | 3.17 ms | 87.0 | 104.0 |
| `media` | 8 | 5/8 | 3 | 3.52 ms | 76.0 | 101.0 |
| `doc` | 8 | 8/8 | 0 | 4.05 ms | 68.5 | 89.0 |
| `store` | 8 | 8/8 | 0 | 2.81 ms | 50.5 | 78.0 |
| `report` | 6 | 6/6 | 0 | 2.71 ms | 61.0 | 76.0 |
| `flow` | 3 | 3/3 | 0 | 3.39 ms | 76.0 | 78.0 |

> `media` 是 5/8：`exif/resize/crop` 共 3 条属**预期失败**（本机 PIL 是残包，走诚实降级）；`convert` 已挪回分母并通过（PNG↔BMP 无损）。

**④ 本机实测边界（非 bench 产物，单次实测，2026-11-21）**

- **E: 盘写库慢有三层**（同机对照实测）：rollback journal 每次 commit **~290 ms**；WAL + 每次新建/关闭连接 **300~430 ms**（关闭会触发 checkpoint）；**WAL + 线程内复用连接、只 commit → 0.0~0.2 ms**（首次 46 ms 建连接）。`store` p50 **2.81 ms** 即由此而来。
- **本机 `PIL` / `lxml` 是残包**（能 `import` 但缺核心对象）→ `optdep` 按**能力探测**判定，所以 `media` 的
  JPEG 缩放/转码**诚实报「需要 Pillow」**，不假装成功（对应上表 4 条预期失败）。
- **老 20 action 的规格与行为不变**：`TOOLGROUP.md` 仍有效；工具组仍是 **2 个工具**，只是 action 从 20 变 31。

### 11.6 DSH 调用率实测（v1.0 适配层）（工具组「做得好」≠「被调用」）

**测什么**：DSH 到底有没有在用它。数据源是 DSH 会话事件流（`$DSH_HOME/sessions/*/*/session.v4.jsonl.zstd`，
只读），不是模型自述。脚本 `scripts/bench_dsh_usage.py`，口径与推导见 [DSH_ADOPTION.md](DSH_ADOPTION.md)。

**改动前基线（2026-11-21 20:5x，48 个主会话 / 82 个子代理会话已排除）**

| 指标 | 实测 |
|---|---|
| 真人提问 / 工具调用 | 230 / 17,390 |
| 会话形态 group / legacy / hidden | **0 / 1 / 47** |
| `mcp__dah__dah` 在工具表里的会话 | **0 / 48（0.0%）** |
| DAH 调用 | **4 次 = 0.02%**（全部 legacy 模式，全部发生在开发会话内） |
| 路由器激活 / 其中提到 dah | 25 / **2** |
| 严格口径机会 → 命中 | 23 → 1（**4.35%**） |
| 宽口径 T1 机会 → 命中 | 51 → 1（**1.96%**） |
| 不可见会话的 T1 命中 | **0 / 49（0%）** |

未命中时模型改用了：`pwsh×1432`、`edit×821`、`read×452`、`write×140`、`grep×84`。

**三个独立原因**：① 工具被 MCP 懒加载隐藏，必须先激活（结构不可调用）；② `profiles.json` 的目录广告
只覆盖旧 20 action，11 个新家族一个字没提；③ `AGENTS.md` §10 的长表实测 0 次自然调用——**指令敌不过工具表里没有**。

**口径（2026-11-21 22:2x 定稿）**：`pinned: true` 只解决**可见性/想得起来**（+399 tokens/请求 = 工具表 2.7%）；
描述、全局指令、技能目录三处统一成**「需要工具时优先调 DAH；它做不了，再自己造工具」**——

- `dah` 描述：`需要工具优先调它…做不了再自己造工具；不确定看dah_help`（schema 从 1,179/398 → **1,136/399**，仍卡双预算内）
- `AGENTS.md` §1.5 标题即口径 + 三级回退阶梯（`flow` → `code write` → `learn capture`）；§10 标题改「要动工具时的第一顺位」
- 技能 `description`：触发词清单 + 「做不了再按阶梯自己造工具」

**判定**：唯一门禁是 **T1 严格口径覆盖率 ≥60%**（内建做不到的活真被交出去）。
T2（内建等价，如读文本文件）在新口径下属**预期被接手**，`t2_over_use` 降级为观察项、**不设线**，
只用来发现空转（同一 action 反复重试、结果没用上）；演进过程与代价见 `docs/DSH_ADOPTION.md` §6。

**复验命令**（重启 DSH 之后）：

```powershell
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py --split 2026-11-22 --detail
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py --gate 0.60   # 只对 T1 严格口径设门禁
```

通过线：`sessions_group_visible_pct = 100%`、`coverage_strict_pct ≥ 60%`、`activation_mentions_dah` 不再增长。
基线快照存 `data/bench/dsh_usage_baseline.json`（历史不可回溯，只能靠 `--split` 前后对照）。

### 11.7 口径修正：从「内建优先」改成「需要工具优先调 DAH」（2026-11-21 22:2x）

用户口径修正：**优先考虑调用这个工具组；它实在不行，再自己造工具**。落到四处文本 + 一条回退阶梯：

| 位置 | 改后要点 |
|---|---|
| `dah/toolgroup.py` 描述 | `需要工具优先调它……做不了再自己造工具；不确定看dah_help`（schema **1,136/399**） |
| `AGENTS.md` §1.5 / §10 | 标题即口径 + 三级阶梯（`flow` → `code write` → `learn capture`）；§10 改「要动工具时的第一顺位」 |
| 技能 `dah-tool-group` 描述 | 触发词清单 + 「做不了再按阶梯自己造工具」 |
| `profiles.json` / `cordis.patch.yml` | 目录广告词同步（旧词是「拼 pwsh 不爽时先用它」） |

判定口径同步改：唯一门禁仍是 **T1 严格口径 ≥60%**；`t2_over_use` 从「负向指标」降级为**观察项**（不设线）。

本轮复验（2026-11-21 22:4x）：

| 项 | 结果 |
|---|---|
| `pytest tests` | **1,766 passed + 1 xpassed / 509.47s**（v1.2.0；junit tests=1,767、failures 0、errors 0、exit 0） |
| `bench_kit.py` | exit 0：families 11/11、calls 91、ok_rate 1.0、崩溃 0、tokens p95 157、latency p95 21.09ms、**schema 1,136/399、enum 31** |
| `bench_toolgroup_v2.py` | exit 0：31/31 全通过 |
| `bench_dsh_usage.py` | exit 0：48 会话 · 232 提问 · 17,617 调用；形态 group 1 / legacy 0 / hidden 47；可见 **1/48**；DAH 调用 5（0.03%，其中分组模式 1）；T1 严格 23→1（**4.35%**，可见会话 1/2 = 50%）；T2 1/11 = 9.09%（观察项） |

> 说明：可见性/调用数的变化只反映「本会话跑通了一次分组模式调用」，**不能当作策略生效的证据**——
> 真正要看的是重启 DSH 之后新会话的 `coverage_strict_pct` 与 `dah_share_pct_of_tool_calls`。
> 本轮未重跑 `acceptance_v02.py`（改动只涉及描述文本/文档/度量口径，pytest + 三个 bench 已覆盖）。

## 12. 诚实失败路径（能力边界）

输入一个 Node.js 项目 SPEC（当前不支持）：

```
状态: failed  阶段: failed  用时: 1714ms
门禁: [('milestone', 'failed')]
报告: data/demo/unsupported-node/ws/.dah/REPORT.md
```

报告明确写「未完成 + 失败原因（missing_file，Node 项目不在确定性生成能力内）+ 下一步」，
并给出证据索引（契约、计划、任务回执、门禁报告）；**不生成伪代码冒充完成**。

## 13. 回归方式

```powershell
cd <repo-root>
<slm2-root>\.venv\Scripts\python.exe -m pytest -o addopts="" -q     # 全量（2026-11-23：2401 passed / 1 xpassed，约 5 分钟）
<slm2-root>\.venv\Scripts\python.exe data\audit_coverage.py         # 子命令覆盖审计（181 探针，见 §15）
<slm2-root>\.venv\Scripts\python.exe data\audit_params.py           # 参数面 + flow + code(test) 审计（92 子命令 + 19 探针，见 §21~§23）
<slm2-root>\.venv\Scripts\python.exe data\e2e_mcp_stdio.py          # 真子进程 MCP 传输层 e2e（见 §24）
<slm2-root>\.venv\Scripts\python.exe data\analyze_calls.py          # 账本：失败率 + 失败**归类** + 原因排行（见 §24/§25）
<slm2-root>\.venv\Scripts\python.exe data\audit_reason.py           # 失败原因归一化 + 归类 审计（见 §24/§25）
<slm2-root>\.venv\Scripts\python.exe data\mine_failures.py          # 历史 payload 复盘：失败归类 + 待修 bug 清单（见 §25）
<slm2-root>\.venv\Scripts\python.exe data\audit_prompt_surface.py   # 常驻提示面成本 + 31 action 召回覆盖（见 §26；超预算/漏点名退出码 1）
<slm2-root>\.venv\Scripts\python.exe data\gen_dispatch_doc.py --check  # 离线全表 docs/DAH_DISPATCH.md 是否与注册表一致（见 §26）
<slm2-root>\.venv\Scripts\python.exe data\verify_help_notes.py     # help 前缀命中 + 族级要点是否能查到（见 §26）
<slm2-root>\.venv\Scripts\python.exe data\fuzz_dispatch.py          # 畸形参数模糊审计：不抛异常 / 失败必带下一步（见 §28）
<slm2-root>\.venv\Scripts\python.exe data\audit_correctness.py        # 差分正确性审计：与 stdlib 独立算出的值对账（见 §29/§30）
<slm2-root>\.venv\Scripts\python.exe data\audit_visibility.py         # 可见性审计：payload 实质内容是否出现在正文（见 §32；--selftest 验探测器）
<slm2-root>\.venv\Scripts\python.exe data\audit_live_version.py        # 版本漂移：常驻 MCP 进程跑的是不是磁盘这一版（见 §33；--selftest 只验判据）
<slm2-root>\.venv\Scripts\python.exe data\verify_cron.py              # cron 扩展语法与独立实现逐条对账（见 §34；--selftest 先验裁判）
<slm2-root>\.venv\Scripts\python.exe data\verify_office.py            # doc 家族：OOXML 结构 + 往返 + PDF 文本（见 §38）
<slm2-root>\.venv\Scripts\python.exe data\verify_net.py               # net：HTTP gzip/charset/头 + HTML 抽取质量，本地服务当裁判（见 §39）
<slm2-root>\.venv\Scripts\python.exe data\verify_media.py             # media：尺寸/主色/往返/SVG/元数据，自造图当裁判（见 §40）
<slm2-root>\.venv\Scripts\python.exe data\verify_sys.py               # sys：env 打码/exec 策略与错误分类/内存磁盘端口对独立来源（见 §41）
<slm2-root>\.venv\Scripts\python.exe data\verify_store.py             # store：类型往返/LIKE 转义/TTL 边界/队列 FIFO/计数器（见 §42）
<slm2-root>\.venv\Scripts\python.exe data\verify_learn.py             # learn/recall：自进化闭环 + prune/govern 确认门禁（见 §43）
<slm2-root>\.venv\Scripts\python.exe data\verify_code.py              # code：备份/回滚/锚点安全/diff 语义/失败文案（见 §44）
<slm2-root>\.venv\Scripts\python.exe data\verify_context.py           # context：记账不变量（不静默丢事实）/预算/归类/恢复（见 §45）
<slm2-root>\.venv\Scripts\python.exe data\verify_file.py              # file：字节保真/编码保留/确认闸/回收站（见 §46）
<slm2-root>\.venv\Scripts\python.exe data\verify_text.py              # text：10 子命令逐字符对账（见 §47）
<slm2-root>\.venv\Scripts\python.exe data\verify_data.py              # data：过滤/分组聚合/JSON/校验/只读闸（见 §48）
<slm2-root>\.venv\Scripts\python.exe data\verify_diagnose.py          # diagnose：14 类报错归因 + 结论可读性（见 §49）
<slm2-root>\.venv\Scripts\python.exe data\verify_reason.py            # reason：决策与手算加权对账（见 §50）
<slm2-root>\.venv\Scripts\python.exe data\verify_capability.py        # capability：自述真实性 + 家族可发现（见 §51）
<slm2-root>\.venv\Scripts\python.exe data\verify_spec.py              # spec：模糊需求门控 + 答案落地（见 §52）
<slm2-root>\.venv\Scripts\python.exe data\verify_report.py            # report：文档结构/转义/骨架/顺序（见 §53）
<slm2-root>\.venv\Scripts\python.exe data\verify_bridge.py            # bridge：sidecar 状态与可用性（见 §54）
<slm2-root>\.venv\Scripts\python.exe data\verify_design.py            # design：深色生效 + 数据溯源（见 §55）
<slm2-root>\.venv\Scripts\python.exe data\verify_bigproject.py        # bigproject：改名安全闸 + 失败可读（见 §56）
<slm2-root>\.venv\Scripts\python.exe data\verify_help.py              # help：查询质量 + 无命中不烧预算（见 §57）
<slm2-root>\.venv\Scripts\python.exe data\verify_flow.py              # flow：变量传递 + 失败语义（见 §58）
<slm2-root>\.venv\Scripts\python.exe data\verify_calc.py              # calc：精度/财务舍入/合计语义（见 §59）
<slm2-root>\.venv\Scripts\python.exe data\verify_think.py             # think：步骤可回溯 + 不编造（见 §60）
<slm2-root>\.venv\Scripts\python.exe data\verify_verify.py            # verify：门禁诚实 + 失败可操作（见 §61）
<slm2-root>\.venv\Scripts\python.exe data\verify_research.py          # research：本地证据相关性（见 §62）
<slm2-root>\.venv\Scripts\python.exe data\verify_search_quality.py    # 检索质量：长查询不许退化（见 §63）
<slm2-root>\.venv\Scripts\python.exe data\verify_deliver.py           # deliver：参数写法 + 产物可跑（见 §64）
<slm2-root>\.venv\Scripts\python.exe data\audit_param_style.py        # 两种传参风格等价性（见 §65）
<slm2-root>\.venv\Scripts\python.exe data\audit_examples.py           # 示例可执行性（见 §66）
<slm2-root>\.venv\Scripts\python.exe data\audit_budget.py             # budget_tokens 遵守性（见 §67）
<slm2-root>\.venv\Scripts\python.exe data\audit_routing.py            # 路由准确性：训练 100% / 独立 67.6%（见 §68）
<slm2-root>\.venv\Scripts\python.exe data\verify_flow_template.py     # flow 模板变量归属（见 §69）
<slm2-root>\.venv\Scripts\python.exe data\smoke_mcp_stdio.py          # 冷启动 MCP 全链路（见 §70）
<slm2-root>\.venv\Scripts\python.exe data\audit_task_only.py          # 只传 task 的合格性（见 §71）
<slm2-root>\.venv\Scripts\python.exe data\verify_cn_search.py         # 中文检索质量（见 §72）
<repo-root>\run.bat accept --full                                # 一条命令真实验收（pytest/MCP/安装/新能力/模型模式/sidecar/demo）
<repo-root>\run.bat bench                                        # 性能/意图/上下文/推理/大项目/桥接
<repo-root>\run.bat demo --cleanroom                             # 交付硬门禁（三个项目，约 12~13s）
<slm2-root>\.venv\Scripts\python.exe scripts\demo_reflection.py      # 反思经验真实回放（旧 24 命中 / 新 0 命中）
<slm2-root>\.venv\Scripts\python.exe scripts\e2e_model.py            # DSH headless 真跑「DAH 当模型」（需 gateway 8092）
```


## 14. 联网检索重建（v1.3，2026-11-22）

### 14.1 起因：用户报「问技术问题却回词典释义」

用户原话：搜 `phase vocoder phasiness` 得到的是「Phase 词典释义」，并列举 Wikipedia、
web.archive.org、Sound on Sound(403)、Antares(403)、百度百科(robots)、NCBI(robots)、
Semantic Scholar(429)、Celemony(纯 JS)、pyworld readthedocs(68 字符重定向页) 全部不可达。

### 14.2 实测根因：不是「截断」，是上游降级 + 我们的层没有质量判定

逐个探针（`data/probe_*.py`）测出的**硬事实**：

| 现象 | 实测证据 | 结论 |
|---|---|---|
| 「多词查询被截断成首个 token」 | 直连 Bing（不走 SearXNG）对 `phase vocoder` / `phasiness` / `phase` 三个查询返回**逐字节相同**的词典页；`webassembly tail call proposal` 返回 `aiduanju.blog`/`hongdouapp.com`/`reel-store.com`（成人短剧站）；`zstandard frame format spec` 返回 `zhihuishu.com`/`online-dice.com` | **不是截断，是 Bing 对本机 IP 返回语义无关结果**。HTTP 200、10 条、结构完整，所以能骗过「成功」判定 |
| 参数能救吗 | 试过 `ensearch=1` / `mkt=en-US` / `setlang=en` / `form=QBLH` / `format=rss` / `cc=US` / cookie 会话预热（拿到 13 个 cookie） | **全部无效**，词典页照旧 |
| 其余引擎 | Baidu 全系列（www/m/xueshu）→ `百度安全验证`(2649B)；Sogou 桌面 → 3811B 封禁页；360 → 恒 0；Yandex → SmartCaptcha；Mojeek → 403；Stract → 404；4get → 空壳 | 通用中文引擎全不可用 |
| 被墙 | wikipedia / web.archive.org / html.duckduckgo.com / searx.be / startpage / r.jina.ai | 代理 7890/7891 不通 |
| 官方 API | StackExchange `throttle_violation`（配额封 28000s）；OpenAlex 429 需 key；Semantic Scholar 429；GitHub code search 401 | 需要凭据或已死 |
| **可用** | `api.mwmbl.org`(14/38 条)、HN Algolia、arXiv、Crossref、DOAJ、npm、crates、PyPI、api.github.com、MDN、handwiki.org、**wap.sogou.com**、search.marginalia.nu | 这些是重建后的召回主力 |

### 14.3 改造后的架构

```
问题 ─┬─ SearXNG general（bing + mwmbl）              ┐
      ├─ SearXNG it（mdn / microsoft learn / hackernews）│
      ├─ 直连 mwmbl（社区索引，中位 1.4s）               ├─ 并发 ─→ 融合排序 ─→ 质量门禁
      ├─ 直连 sogou 移动版（仅中文查询）                  │                    │
      ├─ 官方 API（crossref / ghrepos / hn / …）         │                    ├─ 判定跑题
      └─ 规范解析器（RFC/PEP/CVE 编号→固定 URL）          ┘                    │
                                                        └─ 跑题则改写查询 + marginalia 重试（自救）
```

新增/改动模块：

- `dah/search/engines_open.py` —— mwmbl（JSON，`title`/`extract` 是**分段**数组必须整段拼接；
  含 wikipedia→handwiki 镜像替换并保留原 URL 说明）+ marginalia（**sst 两步握手**：
  挑战页取一次性令牌→带 `sst` 重试，节流 1.5s + 退避；限定 `<main>` 过滤页脚噪声）
- `dah/search/engines_cn.py` —— sogou 移动版（关键发现：`m.sogou.com` 已封，
  **`wap.sogou.com` 同后端仍可用**；结果链接的 `url=` 参数才是真实地址）
- `dah/search/degrade.py` —— 确定性质量门禁（纯函数、零网络、零 LLM）
- `dah/search/rank.py` —— 新增 `JUNK_PENALTY=0.25`（词典/垃圾域降权）、
  `CURATED_BOOST=0.10`、`trusted_hits` 腿（位置先验 0.75）
- `dah/search/searx.py` —— 支持 `engines=` 定向查询（自救时只问策展引擎）
- `dah/kit/netops.py` —— `net sub=search` 把门禁结论透传给模型

### 14.4 质量门禁规则（`degrade.assess`）

| # | 条件 | verdict / reason |
|---|---|---|
| 1 | n == 0 | degenerate / `empty` |
| 2 | 词典域占比 ≥0.6 且实词 ≥2 | degenerate / `dictionary-hijack` |
| 3 | `junk_ratio >= 0.5` | degenerate / `junk:<类别>` |
| 4 | `rare_recall == 0` 且实词 ≥2 | degenerate / `rare-token-miss:<词>` |
| 5 | `coverage < 0.34` 且 n ≥5 | degenerate / `off-topic` |
| 6 | `0.34 <= coverage < 0.6` | suspect / `low-coverage` |
| 7 | 单一域名且 n ≥5 | suspect / `single-domain` |
| 8 | 其它 | ok |

两个关键设计：

- **`coverage` 必须词边界匹配**。朴素子串会把 `standard` 算成命中 `zstandard`、`spec` 算成命中
  `specification`，实测把 `zstandard frame format spec` 的覆盖率虚高到 **1.00**（前 5 条里 3 条是
  `FORMAT (Transact-SQL)` / `.NET standard numeric formats` / `VideoFrame: format property`）。
- **`rare_recall` 抓「最独特 token 一个都没出现」**。Bing 词典劫持时 `phase` 到处都有
  （coverage 不低），但 `phasiness` 一个都没有 → 一眼看穿。
  故意**不加**「rare_recall 偏低 → suspect」的软规则：实测会误杀（一个含正确 Wikipedia 答案的
  5 条结果集，因为 `phasiness` 只出现在 1/5 摘要里就被标可疑）。

### 14.5 前后对比（同一批查询，`data/accept_search.py` 可复跑）

| 查询 | 改造前 top-3（实测） | 改造后 top-3（实测） |
|---|---|---|
| `phase vocoder phasiness` | `ejarmand/looper` issue、**`global.bing.com/dict`（词典）**、**`dictionary.cambridge.org`（词典）** | **Wikipedia Phase vocoder**、**`doi.org/10.1109/aspaa.1997.625603`（Laroche & Dolson 正典论文）**、HAL「Phase vocoder and beyond」 |
| `webassembly tail call proposal` | `pmatos/funk` issue、**`WebAssembly \| MDN`（泛首页）**、`webassembly.org` 首页 | **`v8.dev/blog/wasm-tail-call`**、lobste.rs 讨论、WebKit `bugs.webkit.org?id=215275` |
| `rust borrow checker` | GitHub issue、MS Learn 视频、**`cricinfo.com`（新西兰印度板球赛程）** | Eric Chiang 博客、SO `borrow-checker` 标签页、`osa1.net`、LogRocket |
| `zstandard frame format spec` | **`FORMAT (Transact-SQL)`**、`.NET 数字格式字符串`、MDN `VideoFrame.format` | `github.com/facebook/zstd`、MDN `Glossary/Zstandard`、知乎 zstd 实测文（**仍有 Crossref 噪声**，见边界） |
| `RFC 9113 HTTP/2 header compression` | RFC 9113 正确但后续是泛 RFC 页 | `datatracker.ietf.org/rfc7541`（HPACK 正解）、`rfc-editor.org/rfc/rfc9113`、HTTPWG 邮件列表 |
| `相位声码器 phasiness 消除` | Azure 博客、Windows 处理器要求（**全覆盖跑题**） | 正典论文 `doi.org/10.1109/aspaa.1997.625603`、`lewark/pvc` issue；门禁如实报 `off-topic` |

聚合指标（6 查询）：**junk@8 从 0.104 → 0.000**；`phase vocoder phasiness` 的词典页从
top1/top3 完全消失（`JUNK_PENALTY` 生效）。

### 14.6 诚实边界

1. **本机没有可用的通用大引擎**。Bing 降级、Google/DDG/Wikipedia 被墙、Baidu/Sogou桌面/360/Yandex 封禁。
   通用网页召回的天花板就在这里，重建能保证的是「不把垃圾当答案」，不是「什么都能搜到」。
2. **Baidu 曾一次性成功**：`phase vocoder phasiness` 拿到百度学术的
   `Phase-vocoder: about this phasiness business`（正典文献），但随后（含等待 20s）持续回验证码页，
   属不可用状态，故未接入。
3. **marginalia 慢且抖**：中位 ~11s，单次最慢观测 ~22s，默认只在「判定跑题」的自救路径用（timeout=14），
   不进主路径。
4. **mwmbl 索引小**：`zstandard frame format spec` 实测真 0 条（不是失败，是它没收录）。
5. **sogou 按 IP 限流**：密集请求后连锁封验证码，冷却约 75s；实现里遇封直接抛带退避提示的错误，不 sleep。
6. **被墙页面无法稳定抓取**：`madmalloc`-style 服务端代理实测成功率约 20%（whateverorigin 已死，
   返回的是它自己的落地页——这一点是被载荷校验抓出来的假成功）。被墙站要稳定覆盖需付费/自建代理。
7. **Cloudflare 403 过不去**：浏览器头只能解决「缺头被误杀」（pyworld/MDN/readthedocs 就是这样救回的），
   真 CF 挑战要 JS + IP 信誉。
8. 门禁是启发式：`rare_recall` 对中文长串按 2 字切块有近似误差；`n < 5` 时不做跑题判定
   （样本太少，判死会误杀）。

### 14.7 复跑

```powershell
$env:DAH_SEARCH_CACHE='0'
<slm2-root>\.venv\Scripts\python.exe data\accept_search.py         # 逐查询质量表
<slm2-root>\.venv\Scripts\python.exe data\probe_searx_new.py       # 逐引擎可用性
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_search_degrade.py tests\test_search_engines_cn.py tests\test_search_engines_open.py tests\test_search_apis.py -o addopts="" -q
```


### 14.8 最终验收数字与不稳定边界（2026-11-22 18:2x 补测）

`data/accept_search.py` 一次全量跑（8 个查询，缓存关闭）：

| case | query | n | cover | junk | 期望源在 top3 | ms | 门禁 |
|---|---|---|---|---|---|---|---|
| user-complaint | `phase vocoder phasiness` | 8 | 1.00 | 0.00 | ✓ | 4729 | ok |
| spec | `zstandard frame format spec` | 8 | 1.00 | 0.00 | ✓ | 2757 | ok |
| lang-internals | `rust borrow checker` | 8 | 1.00 | 0.00 | ✓ | 1897 | ok |
| w3c-proposal | `webassembly tail call proposal` | 8 | 1.00 | 0.00 | ✓ | 2198 | ok |
| rfc | `RFC 9113 HTTP/2 header compression` | 8 | 1.00 | 0.00 | ✓ | 12013 | ok |
| zh-technical | `相位声码器 phasiness 消除` | 8 | 0.25 | 0.00 | ✓ | 1372 | degenerate |
| zh-framework | `Vue3 响应式原理 Proxy 依赖收集` | 8 | 0.60 | 0.00 | ✗ | 1678 | degenerate |
| pkg-usage | `python zstandard stream_reader multi frame` | 8 | 0.80 | 0.00 | ✓ | 7756 | degenerate |

**source hit@3 = 7/8 (88%)、avg junk = 0.000、avg cover = 0.831、avg latency = 4.3s。**

改造前的同批查询：`phase vocoder phasiness` 的 top1/top3 是 Bing 词典页（`global.bing.com/dict`、
`dictionary.cambridge.org`），`webassembly tail call proposal` 的 top2 是 MDN 泛首页，
`rust borrow checker` 的 top4 是 `cricinfo.com`（板球赛程），`相位声码器` 整池是 Azure 博客 +
Windows 处理器要求。**junk@8 从 0.104 → 0.000。**

#### 必须说清的两个不稳定现象

1. **sogou 限流会伪装成「中文查询很差」**。上表里 `zh-technical` / `zh-framework` 判 degenerate，
   是因为那一刻 sogou 移动版正好在冷却（没有 `sogou-mobile` 出现在命中源里）。冷却 ~75s 后再跑，
   同一批查询变成：
   - `相位声码器 phasiness 消除` → 正典论文 + `hifishow.cn`「移相效果」+ `wsisp.com`「音频变速」+
     `tsight.io`「Web 音频变速不变调架构」，门禁 `ok/ok cov=0.75`
   - `Vue3 响应式原理 Proxy 依赖收集` → 腾讯云「Vue3 响应式原理深度解析: Proxy 实现与依赖收集」+
     腾讯云 techpedia + CSDN「Vue3 响应式系统是如何实现依赖收集的」，门禁 `ok/ok cov=1.0 rare=0.6`
   **结论：中文召回质量的上限取决于 sogou 是否在冷却，而这一点用户无法从结果里看出来——
   这就是为什么门禁要把 `degraded` 写进模型可见的 `key` 里。**

2. **同一个查询两次跑，Bing 那一侧的池子每次都不同**（因为它已降级，返回什么不稳定）。
   所以门禁只能可靠抓三类：
   - `dictionary-hijack`（词典域占比 ≥0.6）
   - `junk:<类别>`（实测垃圾域 ≥0.5）
   - `rare-token-miss`（最独特 token 全池 0 命中）
   `head-rare-miss`（前 5 条没有独特 token）只在独特命中沉到第 6 位之后才触发——
   同一查询上一轮触发、下一轮不触发是正常的，**这是弱信号，只判 `suspect` 不判死**。

#### 已知未解决的排名问题（2026-11-23 已解决，见 §14.9）

`zstandard frame format spec` 稳定复现一个排名缺陷：Crossref 的
`DIN SPEC 91380:2016 Serious Games Metadata Format` 会靠标题里的 `SPEC` + `Format` 拿到高
cov 而排到第 1，`format`/`spec` 都是 `_GENERIC_TECH` 里的通用词，但 `_api_score` 用的是**普通 cov**
（没有降权通用词）。**该问题已在 §14.9 修掉**（同时发现它不止是排序问题，还有一层召回缺口）。

#### 复跑

```powershell
$env:DAH_SEARCH_CACHE='0'
<slm2-root>\.venv\Scripts\python.exe data\accept_search.py     # 8 查询质量表
<slm2-root>\.venv\Scripts\python.exe data\verify_gate.py       # 门禁判定逐条
<slm2-root>\.venv\Scripts\python.exe data\e2e_net_search.py    # 模型真正看到的 net sub=search 输出
```


### 14.9 头部正确性：加权覆盖率 + 定位词自救（2026-11-23）

#### 起因

§14.8 记录的那个未解决问题（Crossref `DIN SPEC` 稳压 `zstandard` 真答案）在
2026-11-23 复测时暴露了完整形态：门禁虽然如实报了 `rare-token-miss:zstandard`，
但**这一批结果一条都不该交出去**——头 5 条里 4 条是"某种格式规范"，没有一条讲 zstandard。

复测命令：`python data/verify_live_rank.py`（内部强制 `DAH_SEARCH_CACHE=0`）。

#### 三层根因（逐层实测确认，不是猜的）

| # | 层 | 症状 | 证据 |
|---|---|---|---|
| 1 | `rank._api_score` | Crossref 的 `DIN SPEC 91380 … Metadata Format` 靠 `SPEC`+`Format` 拿**等权覆盖 0.50**，稳压真答案 | 该条 `zstandard` 一次都没出现，却排在 PyPI 包页之前 |
| 2 | `rank.rank_v2` | 只命中 `zstandard`、漏掉 `format`/`spec` 的正确页面，`cov` 只有 0.25 < 0.34 → 被当成「导航页」乘 **0.80 惩罚** | 同一个惩罚当初是为 `Download Python \| Python.org` 加的，这里误伤了正确页 |
| 3 | `search_all` | **整池里根本没有 `zstandard`**：Bing 已降级，官方 API 拿整句做模糊匹配只会命中 `format`/`spec` | 整句问 GitHub 仓库搜索回 `zazaly/SCAF`（漫画格式项目），问 `zstandard` 才回 `facebook/zstd` |

第 3 层是关键：**前两层只是"排错序"，第 3 层是"没有对的可以排"**。
只修排序的话，头名会从「DIN SPEC」变成「另一个格式规范页」，仍然答非所问。

#### 修复内容

**a) 加权覆盖率（`degrade.token_weights` / `weighted_coverage` / `coverage_with_weights`）**

每个实词按「定位价值」给权重，通用词压到地板：

| token | 权重 | 依据 |
|---|---|---|
| `zstandard` | 1.00 | 长词（`0.2 + min(0.8, len/10)` 顶格） |
| `frame` | 0.70 | 长度 5 |
| `format` / `spec` | 0.15 | 命中 `_GENERIC_TECH` → 地板 |
| `3.13` | 0.90 | 长 4（0.6）+ 含数字 0.15 + 含符号 0.15 |
| `c++` | 0.65 | 长 3（0.5）+ 含符号 0.15 |
| 中文 2 字 / 4 字 | 0.70 / 0.90 | `0.5 + 0.1*min(4, len)` |

于是 `DIN SPEC … Metadata Format` 的加权覆盖只剩 **0.15**，而 `Zstandard - Real-time data
compression library` 是 **0.50** —— 等权下两者是 0.50 对 0.25（反的）。

**b) 两处只改"判定口径"，不改权重结构**

- `_api_score` 的贴合度因子换成加权覆盖（不再被通用词骗）；
- `rank_v2` 的 `low-cov` 惩罚改成 **AND**：等权覆盖 <0.34 **且** 加权覆盖 <0.34 才罚。
  真正的导航页两种覆盖率都低（`Download Python` 等权 0.20 / 加权 0.19），惩罚保留；
  只命中定位词的正确页加权覆盖 0.50，不再被误杀。

**c) 两级自救（`search_all`，便宜的先跑完就不跑贵的）**

| 级 | 触发面 | 动作 | 代价 |
|---|---|---|---|
| ① 定位词重查 | `degenerate` **或** `head-rare-miss` | 拿门禁点名的那一个词，并发问 mwmbl + 官方 API（PyPI/npm/crates/GitHub 仓库都是**按名字**索引的） | ~1~3s |
| ② 改写重查 | 只在 ① 没救回时（仍 `degenerate`） | 去首词/罕词提前，问 mwmbl + marginalia | ~11~14s |

两条自救的结果是**叠加**关系：① 的命中（每条都带定位词，精度最高）并到主路最前，② 的择优结果紧随其后。
`pick_best` 的第二顺位也从「coverage」改成「定位词召回」——否则它会挑走那批"覆盖全但没讲 zstandard"的
格式规范页（实测就是这么挑错的）。

**d) 模型可见输出**（`netops._search`）：`picked` 为空但确实救回来时必须单独说一句，
否则模型会以为那些页面上游就排在前面：

```
↻ 整池曾跑题，已用定位词「zstandard」重查补回候选并重排（改善=是）
```

**e) IETF 标题检索腿（`spec.search_rfcs`，2026-11-23 补）**

上面 a~d 解决的是「排在池子里的东西排错了」，但 `zstandard` 这个例子还有一层：
**池子里根本没有规范本体**。Bing 不降级的时候也一样——2026-11-23 21:2x 实测门禁判 `ok`
（`zstandard` 出现在若干标题里），可 top1 是一个随机 GitHub issue，RFC 8478 一次都没被召回。

修法不是继续调排序，而是换一种确定性召回：IETF datatracker 有公开 JSON 接口，
`title__icontains=<定位词>` 是**精确子串**匹配。实测 `zstandard` → 9 条文档，
含 `rfc8478`（Zstandard Compression and the application/zstd Media Type）与 `rfc9659`。
一次请求 ~300ms，与其他腿并发，**不增加延迟**。

三条设计约束（都有理由）：

1. 只对英文查询生效（中文在 IETF 标题里没有可匹配的子串）；
2. 检索词取 `distinctive_tokens()` 里第一个「ASCII 且 ≥6 字符」的词——
   `format`/`spec` 已被排到末位，天然不会被选中；`js`/`go` 这类短词直接不查；
3. 命中并进 `trusted`（位置先验 0.75）而**不是** `authority`（0.9）：标题匹配只能证明
   「这条规范标题里有这个词」，不能证明它回答了问题。给 0.9 会让一条同名无关 RFC
   压掉真答案。定型的 RFC 排在草案前面，quality 0.95 vs 0.6。

**f) 360search 语种闸门（`searx.CN_ONLY_ENGINES`，2026-11-23 补）**

旧结论「360search 恒 0」已过时：它现在有返回，但**只对中文有效**。实测：

| query | 360search 返回的前几条 |
|---|---|
| `Vue3 响应式原理 Proxy 依赖收集` | CSDN「Vue3 响应式系统是如何实现依赖收集的」、腾讯云「Proxy 实现与依赖收集逻辑」…… 6 条全是源码分析长文（**比 Bing 那侧还准**） |
| `zstandard frame format spec` | `pandas.DataFrame.to_stata` / `to_json` / `to_csv`（**完全无关**，还排在返回列表前几位 → 位置先验给它高分） |

所以它不是坏引擎，是**单一语种引擎**：非中文查询里，只丢「360 独家命中」的条目
（被 bing 等共同命中的保留，多家指向同一页是弱证据）。闸门放在 `searx.fetch` 里、
写在缓存之前，语言由 `cjk_ratio(query) >= 0.15` 判定（与 sogou 腿同一个阈值）。

加上 e、f 之后，同一个查询的复跑结果（2026-11-23 21:2x，缓存关闭）：

```
Q: zstandard frame format spec
   verdict=ok cov=1.0 rare=0.5 junk=0.0 pool={'web': 34, 'api': 12} ms=3263
   rescue=空（不需要自救）
 1. [0.745] RFC 8478 - Zstandard Compression and the application/zstd Media Type
            https://www.rfc-editor.org/rfc/rfc8478.html          [ietf-spec]
 2. [0.725] Window Sizing for Zstandard Content Encoding（I-D draft-ietf-httpbis-zstd-window-size）
 3. [0.591] DIN SPEC 91380:2018-06, Serious Games Metadata Format（crossref，无关）
 5. [0.565] RFC 9659 - Window Sizing for Zstandard Content Encoding
```

**规范本体排第 1、草案排第 2，而且完全不依赖自救**——这才是"顶尖"该有的形态：
答案在第一次检索里就被确定性召回，排序只需要不把它压下去。

#### 同一查询的前后对比（实跑，非估算）

| | top1 | 前 3 相关 | `rare_recall` | 门禁 | 自救 | 耗时 |
|---|---|---|---|---|---|---|
| 修复前 | `DIN SPEC 91380 … Metadata Format`（doi.org） | 0/3 | 0.00 | `degenerate rare-token-miss:zstandard` | 改写重查未改善 | 28.2s |
| 修复后 | **`RFC 8478 - Zstandard Compression`**（datatracker.ietf.org） | **3/3** | **0.75** | `ok/ok cov=0.75` | `rescue:locator:zstandard`（① 级救回） | **8.1s** |

修复后的前 5 名：`RFC 8478`（Zstandard 规范本体）、`zstandard · PyPI`、`w3techs Zstandard 使用率`、
`handwiki Zstd`，`DIN SPEC` 沉到第 4。**规范本体（RFC）排第一，这才是"答对"的定义。**

回归对照（另两个查询未被拖坏）：

| query | top1 | 前 3 相关 | 门禁 | 耗时 |
|---|---|---|---|---|
| `phase vocoder phasiness` | `Phase-vocoder: about this phasiness business`（DOI） | 3/3 | `ok/ok cov=1.0` | 3.3s |
| `react useEffect cleanup function` | `useEffect – React`（react.dev） | 3/3 | `ok/ok cov=1.0` | 2.5s |

#### 8 查询验收（`data/accept_search.py`，缓存关闭，2026-11-23 21:2x~21:3x 共 4 次复跑）

| case | query | n | cover | junk | hit@3 | ms | 门禁 |
|---|---|---|---|---|---|---|---|
| user-complaint | `phase vocoder phasiness` | 8 | 1.00 | 0.00 | ✓ | 4.2s~8.1s | ok |
| spec | `zstandard frame format spec` | 8 | 1.00 | 0.00 | ✓ | 1.9s~8.0s | ok |
| lang-internals | `rust borrow checker` | 8 | 1.00 | 0.00 | ✓ | 1.8s~5.0s | ok |
| w3c-proposal | `webassembly tail call proposal` | 8 | 1.00 | 0.00 | ✓ | 1.6s~16.2s | ok |
| rfc | `RFC 9113 HTTP/2 header compression` | 8 | 1.00 | 0.00 | ✓ | 2.6s~14.7s | ok |
| zh-technical | `相位声码器 phasiness 消除` | 8 | 1.00 | 0.00 | ✓ | 2.2s~3.3s | ok |
| zh-framework | `Vue3 响应式原理 Proxy 依赖收集` | 8 | 1.00 | 0.00 | ✓ | 2.2s~7.5s | ok |
| pkg-usage | `python zstandard stream_reader multi frame` | 8 | 1.00 | 0.00 | ✓ | 1.0s~8.0s | ok |

**四次复跑的不变量**：`source hit@3 = 8/8 (100%)`、`avg junk = 0.000`、`avg cover = 1.000`、
`8/8 判 ok`。**唯一在抖的是延迟**（avg 3.0s ~ 7.1s），抖动来源已定位到 `it` 分类那一腿
（mdn + microsoft learn + hackernews 一次问三家，实测 1.8s~15s，会撞 15s 默认超时）。

对比 §14.8 的同一张表：`hit@3 7/8 → 8/8`、`avg cover 0.831 → 1.000`、
`ok 5/8 → 8/8`（三个 `degenerate` 全部消失）。**这一轮没有优化延迟**，只优化正确性。

**这张表必须打两个折扣，否则会被误读成"全好了"：**

1. **Bing 的状态每次都不一样**（web pool 从 11 到 140 都见过）。确定性的部分是
   排序/门禁/自救/规范召回逻辑，不是命中率本身。
   `zstandard` 那次专项复跑（`verify_live_rank.py`）就是在 Bing 更差的时刻做的：
   整池没有规范、门禁一度判 `degenerate`，靠定位词自救把它救回来——数字不同但结论一致。
2. **`zh-framework` 的 hit@3 ✓ 是修正期望表后才成立的**：旧期望表只列
   `vuejs.org/juejin/知乎/博客园`，而这条查询在国内最现实的正确答案来源是腾讯云开发者社区 + CSDN。
   2026-11-22 那轮把"答对了"记成了 ✗，属于验收标准写错，不是检索错。已在
   `data/accept_search.py` 的期望表里补上 `tencent.com` / `csdn.net` 并注明原因。

#### 仍然存在的问题（如实记录，留给下一轮）

1. ~~导航/索引页靠位置先验挤到前面~~ → **2026-11-23 已修**（见 §16）。做法是关键：不能靠"引擎可信度"，
   那是同一个数乘所有同引擎结果、次序不变；而是新增 `hit.is_index_page()` 识别
   **章节/语言/版本索引页**（`/zh-cn/`、`/3/`、`/guide/`、`/latest/`），并且**只在它同时双低覆盖时**额外压一档
   （0.80 → 0.40）。实测 `python zstandard stream_reader multi frame`：`docs.python.org/zh-cn/` 从第 1 掉到第 3，
   头两名变成 SO 的 zstandard 标签页 + PyPI 的 zstandard 包页。
2. **「拆开 it 腿并发」已被实测否掉，别再试**。`it` 分类里三家单独问各 1.0~3.6s、
   一次问分类 3.3~8.0s，看起来拆开能省，实测**更慢**（SearXNG 内部串行，三个请求在它那里排队）：
   `phase vocoder phasiness` 3305ms → 5184ms、`rust borrow checker` 4920ms → 8017ms。
   所以延迟不是靠"多开请求"能解决的；要压 `it` 腿只能少问引擎（会丢召回）或改 SearXNG 并发配置。
3. **延迟上限由 `it` 腿决定**（15s 默认超时，实测 1.8s~15s+）。
   本次没动它，因为拿不到"该给多少"的证据；要动就先采一份分引擎延迟分布再说。
4. **IETF 标题检索只覆盖 IETF**。W3C / WHATWG / Khronos / OASIS 的规范没有同类公开检索接口，
   `zstandard` 这类能确定性拿到的只是恰好因为它是 IETF 文档。要通用化需要给每个标准组织写适配器。

#### 测试

```powershell
# 本层全部单测（离线，零网络）
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_search_degrade.py tests\test_search_pipeline.py tests\test_search_searx.py tests\test_search_spec.py -o addopts="" -q
# 111 + 7 + 16 = 全绿（degrade/pipeline 111、searx 7、spec 16）

# 全量
<slm2-root>\.venv\Scripts\python.exe -m pytest tests -o addopts="" -q
# 2239→2242 passed, 1 xpassed（本轮净增 42 条：权重/加权覆盖/pick_best 13、定位词自救 7、
#                          searx 语种闸门 7、IETF 标题检索 12、head-rare-miss 触发 1、其余为参数化补齐）

# 离线复现 2026-11-22 那次错排（DIN SPEC 压 zstandard），不联网
<slm2-root>\.venv\Scripts\python.exe data\verify_apirank.py
```

#### 诚实边界

1. **定位词自救依赖「那个词能被按名字索引到」**。`zstandard` 能（PyPI/GitHub/mwmbl 都有），
   但一个纯概念词（`phasiness`）只能靠 ② 改写回去问策展引擎，因为包索引里没有它。
2. **① 只补召回、不替换整池**。这是刻意的：单 token 查询会丢上下文，所以它拿回来的候选
   要跟原池一起重新融合排序，而不是直接顶掉原池。
3. **定位词可能被误选**。`_locator_of` 只接受 ≥3 字符的 ASCII 词（`js`/`io` 这种单查会把整池换成同名噪音）；
   中文 2 字块仍可能歧义，此时 ② 级会兜底。
4. **`pick_best` 用 `rare_recall` 做第二顺位会偏向小集合**：一个 2 条全含定位词的集合，
   可能赢过一个 10 条含 8 条的集合。因为它的下游动作只是"把这些候选并到池子前面重排"，
   多挑几条少挑几条不影响正确性，所以接受这个偏向。
5. 这些改动都**没有**让 Bing 变好。Bing 依旧是降级状态；变的只是「我们还会不会把它的垃圾当答案」。

#### 复跑

```powershell
$env:DAH_SEARCH_CACHE='0'
<slm2-root>\.venv\Scripts\python.exe data\verify_apirank.py    # 离线：权重/加权覆盖/错排复现（不联网）
<slm2-root>\.venv\Scripts\python.exe data\verify_live_rank.py  # 联网：三查询头部正确性
<slm2-root>\.venv\Scripts\python.exe data\e2e_net_search.py    # 模型真正看到的 net sub=search 输出
```


## 15. 子命令覆盖审计（2026-11-23）

### 15.1 治的是什么病

`dah/kit/spec.py` 是**单一事实来源**：schema 的 enum、`dah_help` 目录、自动路由、
`capability` 报告全由注册表生成。好处是加能力只改一处；**代价是注册表不知道实现里有没有**——
家族模块声明了 `sub` 却没实现时，注册表照样把它写进文档和 enum。

模型看到的效果就是：`dah_help query=file` 里写着 `compare`，真调用回
`ok=false 未实现 sub=compare`。这类漂移是「工具组不完美」里最难被用户看见的一种：
schema 看着齐全，调到才发现少一块。所以要有一条**确定性探针**把每个家族 × 每个子命令真跑一遍。

### 15.2 判定口径（不是"跑通就行"）

没给参数时绝大多数子命令本来就该失败（"缺 path"），所以不能用 ok/不 ok 当判据。分类规则：

| 探针结果 | 判定 | 理由 |
|---|---|---|
| `ok=true` | 通过 | 有产出 |
| `ok=false` 且信息是参数/路径/上游/安全确认问题（缺、需要、必须、非法、确认、超时…） | 诚实失败（通过） | 没给参数当然失败，这是契约要求的诚实失败 |
| `ok=false` 且信息含 `未实现` / `不支持` / `没有实现` | **缺陷** | 注册表说有，实现说没有 |
| `ok=false` 且信息含 `内部异常` / `Traceback` | **缺陷** | handler 崩了（被兜成可读失败，但那是 bug） |
| 抛异常 / 子进程超时 / payload 缺 `ok` 键 | **缺陷** | 违反契约 |

### 15.3 安全：整套跑在沙箱里

审计会真的调用写类子命令（`file write` / `store clear` / `learn capture` …），所以：

- 父进程给**每个 action 起独立子进程**，`DAH_DATA_DIR` 和 `cwd` 都指到临时目录 → 写就写在临时目录里，跑完删掉；
- 单只 action 超时 40s 独立击杀 → 卡死的 handler 判缺陷，不拖住整轮；
- **主动跳过 6 个**会拉起外部 sidecar / 连网 / 跑真项目门禁的 action（`bridge`/`computer`/`vision`/
  `research`/`deliver`/`verify`），并在报告里写明理由——不假装审计过。

### 15.4 结果（2026-11-23 首跑）

```
审计 25 / 31 个 action、181 个子命令
合计 181 条探针：ok=28 诚实失败=153 缺陷=0
```

**0 缺陷**：注册表声明的每个子命令，实现都真的接住了（失败的都是"缺参数"类诚实失败）。
这条结论本身有价值——它是「28 条找不到」的反面：**没有"文档写着、实现没有"的洞**。

顺带纠正了一个误判：`store sub=clear` 第一次被判缺陷，实际是**安全护栏在正常工作**
（"清空需 confirm=true"）——所以 `确认`/`confirm` 被加进"诚实失败"词表。
这类误判提醒：审计脚本自己也要被审。

### 15.5 复跑

```powershell
<slm2-root>\.venv\Scripts\python.exe data\audit_coverage.py                # 全量（约 60~90s）
<slm2-root>\.venv\Scripts\python.exe data\audit_coverage.py --action file   # 只审一个家族
<slm2-root>\.venv\Scripts\python.exe data\audit_coverage.py --json          # 机器可读
# 退出码：0 = 无缺陷；1 = 有缺陷（可直接接 CI）
```

加新家族 / 改子命令后跑一次；有缺陷它会逐条列出 `action + sub + 原因`。


## 16. 索引页降权：`hit.is_index_page`（2026-11-23）

### 16.1 起因：§14.9 遗留的第 1 条

`python zstandard stream_reader multi frame` 复跑时出现 top1 = `docs.python.org/zh-cn/`
（"Python 3.15.2 documentation"，一个**语言索引页**），而 PyPI 的 zstandard 包页排到第 3。

### 16.2 为什么"调引擎可信度"修不了（先否掉一条错路）

第一反应是给 Bing 调低位置先验（它已降级，名次不该等于满分）。但这是**无效**的：
位置先验是 `0.48 × pos`，所有 bing 结果乘同一个可信度系数，**同引擎内部次序完全不变**。
那条导航页和包页都是 bing 来的，所以缩谁的系数都一样，先后关系纹丝不动。

真正要修的是「**这一条是入口页**」这个**内容属性**，不是「它来自哪家引擎」。

### 16.3 修法：新增 `hit.is_index_page()`，只在"双低覆盖"时额外压一档

不并进 `is_homepage`（那个语义是"站点/产品首页"，已被契约测试钉住：`python.org/downloads/` 不算首页），
而是新增一层更常见的导航形态识别——**章节 / 语言 / 版本索引页**：

| 判据（都要求路径以 `/` 结尾，即指向目录） | 命中例 |
|---|---|
| 最后一段是入口词（`docs`/`guide`/`api`/`reference`/`manual`/`latest`/`stable`/`overview`/`download`…） | `vuejs.org/guide/`、`docs.rs/serde/latest/` |
| 最后一段是语言/地区标签 `^[a-z]{2}(-[a-z]{2,4})?$` | `docs.python.org/zh-cn/`、`example.com/en/` |
| 最后一段是纯版本号 `^\d+(\.\d+)*$` | `docs.python.org/3/` |

**刻意不收**（都是常见的一手答案页，误杀代价高）：`pypi.org/project/zstandard/`（包名）、
`docs.rs/serde/latest/serde/`（crate 名）、`docs.python.org/3/library/asyncio.html`（具体文档文件）、
`github.com/facebook/zstd`（仓库根，另有 `repo-root` 惩罚）、`fastapi.tiangolo.com/tutorial/`（教程本体）。

惩罚**挂进 `low-cov` 分支**，即「索引页 **且** 等权覆盖 <0.34 **且** 加权覆盖 <0.34」才从 0.80 压到 **0.40**。

**这个位置是关键，不是细节**：一开始我把索引页做成独立分支（不管覆盖一律 0.60/0.40），
结果 `test_search_all_merges_three_legs` 立刻抓到误杀——问 `python documentation` 时
`docs.python.org/3/` **就是正确答案**（cov=1.0），按入口页压下去会把它压到 SO 的泛答案后面。
所以改成「只有它连内容页都不是（双低覆盖）时才加罚」。

### 16.4 效果（实跑，两次复跑次序一致）

```
Q: python zstandard stream_reader multi frame        verdict=ok cov=1.0 rare=0.125
 1. Newest 'zstandard' Questions - Stack Overflow      [web  pos=0.91 cov=0.28 low-cov +策展索引]
 2. zstandard — 0.23.0 — Zstandard bindings for Python [api pypi rank=1.00 q=0.90]
 3. Python 教程 — Python 3.15.2 文档                    [web  pos=0.45 cov=0.20 low-cov +官方文档]
```

修前：`docs.python.org` 第 1、包页第 3；修后：**SO zstandard 标签页 + PyPI 包页占住前二**，索引页第 3。

8 查询验收（两次连续复跑，缓存关闭）：两次都是 `source hit@3 = 8/8`、`avg junk = 0.000`、
`8/8 判 ok`；`avg cover` 1.000 / 0.975，`avg ms` 2813 / 6093（延迟抖动仍来自 `it` 腿，与本次改动无关）。

### 16.5 测试

```powershell
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_search_pipeline.py -o addopts="" -q
```

新增 4 条：`is_index_page` 12 个 URL 的正反例、「语言索引页必须沉到包页之后」、
「索引页覆盖得住查询时不许罚」（防误杀）、「索引页惩罚必须挂在双低覆盖分支里」。

### 16.6 诚实边界

- 这是**形态启发式**，不是语义判断：`fastapi.tiangolo.com/tutorial/` 也是索引页，但不收——
  宁可漏判（漏判只是少降一档），也不误杀常见的一手答案页。
- 入口词表是手工维护的（15 个）。新增站点若用别的入口词（`handbook`/`cookbook`），需要加一行。
- 它只影响**排序**，不影响门禁判定（`degrade.assess` 仍按等权覆盖判整池）。


## 17. 路由命中率：46/46（2026-11-23）

### 17.1 这一维治的是什么

"工具组好不好"有一半在实现，另一半在**模型想不想得到调它**。这一半由
`tg.classify(task)`（关键词权重打分 + 家族级 tie-break）决定，`scripts/bench_trigger.py`
用 46 条真实口语请求守住它（门槛 `top1_accuracy ≥ 0.93`、样本 ≥30，**不放宽阈值、不删样本**）。

### 17.2 首测：45/46（97.83%）

唯一未命中：

```
✗ [解包解码/严格] 这段转义字符帮我还原成正常文字
    期望 decode　实际 text（score=5）　前 3 候选：['text', 'decode']
```

**为什么输**（算出来的，不是猜的）：`text` 有「转义」权重 3、EXTRA 表里还有「文字」2 → 5 分；
`decode` 只有「转义」2 +「还原」2 → 4 分。语义词库里 `text` 把「转义」定得更重。

### 17.3 修法：只加**短语级**关键词，不动单词权重

给 `decode` 加两条短语：

| 新关键词 | 权重 | 为什么是短语而不是改单词 |
|---|---|---|
| `转义字符` | 3 | 「转义字符」几乎只出现在"这是段编码后的东西"，指向 decode；而「转义」本身也是 text 的正经词（`text sub=unescape`） |
| `还原成` | 4 | 「还原成正常文字」= 反解编码。如果把单词「还原」从 2 提到 3，会把「把图片还原成原尺寸」这类**媒体**请求也拉向 decode——那是误伤 |

两条都先确认过**无同词同权重跨家族冲突**（`kit.validate()` 的 `_cross_validate` 会拦），
加完 `validate()` 仍然 CLEAN、31 家族 / 92 个 kit 子命令不变。

### 17.4 结果

```
样本数：46（要求 ≥30）
top1 命中率：1.0000（46/46，门槛 0.93）
严格 top1（模糊条目也要求 top1）：1.0000
模糊条目命中率（前 3 候选）：1.0000（5 条模糊样本）
零信号样本（无任何关键词命中 → 弃权）：0 条
路由耗时：平均 0.6607ms ／ p50 0.535ms ／ p95 1.027ms（10 轮 × 46 条）
全部命中 ✅
```

同一个用例也进了 `tests/test_toolgroup.py` 的 `ARBITRATION_CASES`（两处用例都吃这张表：
`tg.classify` 与工具入口 `_header(text)` 的路由必须一致），所以这条修复有双重保护。

### 17.5 复跑

```powershell
<slm2-root>\.venv\Scripts\python.exe scripts\bench_trigger.py                  # 46 条口径，门槛 0.93
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_toolgroup.py -o addopts="" -q
```


## 18. 检索总预算：给工具调用一个确定的等待上限（2026-11-23）

### 18.1 先纠一个我自己的误判

上一轮我写"延迟上限由 `it` 腿决定（15s 默认超时）"。这次先采分布再动手，结论**不成立**：

`data/probe_it_latency.py`（8 查询 × 3 轮 = 24 样本，关缓存、每条间隔 1s）：

```
p50 = 1290ms   p75 = 1775ms   p90 = 2790ms   p95 = 3644ms   mean = 1460ms   max = 4633ms
失败 0/24
```

`it` 腿单独跑根本不吃 8~16s——那些观测是我当时**一边跑探针一边跑 bench**造成的自干扰。
所以"给它加/减超时"是错的方向，先纠正记录。

### 18.2 真正的问题：总延迟 = 最慢那条腿，而最慢的是谁每次都不一样

`data/probe_leg_breakdown.py` 在**真实编排里**逐腿计时（包一层 `_Safe.call` 记录每腿耗时）：

| 查询 | 总耗时 | 决定总延迟的腿 | 该腿耗时 |
|---|---|---|---|
| `RFC 9113 HTTP/2 header compression` | 4307ms | searx.general | 4300ms |
| `webassembly tail call proposal` | 5950ms | IETF 标题检索 | **5945ms** |
| `Vue3 响应式原理 Proxy 依赖收集` | 3641ms | 官方 API | 3635ms |
| `python zstandard stream_reader multi frame` | 2008ms | mwmbl | 2004ms |

四条查询，四个不同的瓶颈。**所以逐腿调超时只是把问题挪个位置**——只有「总预算」能给调用方
一个确定的承诺：到点返回，缺了哪条腿如实说。

### 18.3 实现

1. **`SEARCH_DEADLINE_MS`（默认 9000）**，`DAH_SEARCH_DEADLINE_MS` 可覆盖，`search_all(deadline_ms=…)` 可单次覆盖。
   定 9s 的依据：正常总耗时 2~4s（8 查询验收实测），9s ≈ 2~4 倍余量，正常查询不会被截断。
2. **到点只收已完成的腿**：`wait(futures, timeout=剩余)`；没回来的写
   `errors: "deadline：主路 9000ms 预算内未返回（该腿结果已放弃）"`，并在 payload 报
   `deadline_ms` / `overdue`（被放弃的腿数）。**被截断的检索必须能被看见**，否则模型会以为"这就是全部"。
3. **自救吃同一笔预算**：剩余 <1.5s 不做定位词重查、<4s 不做改写重查，理由写进 `rescue.skipped`。
   否则最坏情况 = 主路 9s + 自救 14s ≈ 23s，预算就形同虚设。
4. **`spec.search_rfcs` 的 socket 超时 4.0s → 2.5s**：`urlopen(timeout=…)` 是**单次 socket 操作**超时，
   不是总超时。实测请求 4.0s 超时的那条腿实际跑了 **5945ms**；降到 2.5s 后同一查询该腿变成
   **3163ms**（省 2.8s），且仍然拿回 3 条 IETF 文档。

### 18.4 踩到的坑：`with ThreadPoolExecutor` 会把预算悄悄废掉

第一版收完 deadline 就返回了，但**函数整体仍然阻塞**——因为标准写法

```python
with ThreadPoolExecutor(max_workers=10) as pool:   # 退出时 shutdown(wait=True)
    ...
```

退出 `with` 时会 join 所有线程，把"到点返回"重新变回"等最慢的腿"。
实测：预算 150ms + 一条 600ms 的慢腿 → 仍然阻塞 **600ms** 才返回（`test_search_all_keeps_fast_legs_and_drops_slow_one_at_deadline` 就是拿这个数字当断言的）。

修法：新增 `_LazyPool`，`__exit__` 用 `shutdown(wait=False, cancel_futures=True)`——排队中的腿直接取消，
已在跑的让它跑完（结果丢弃）。代价是慢腿线程会活到它自己的超时（有上界：searx 15s / mwmbl 12s / apis 各自超时），
不会无限挂住。主路与改写自救两处都换成了它。

### 18.5 验收（缓存关闭，`data/accept_search.py`）

```
8/8 查询：budget: deadline=9000ms overdue=0
source hit@3 = 8/8 (100%)  avg junk = 0.000  avg cover = 1.000
逐条耗时：1319 / 3470 / 3838 / 5894 / 6039 / 8027 / 8761 / ... ms（avg 5709）
```

**`overdue=0` 是重要信息**：这一轮上游没出现 >9s 的腿，所以预算网没被触发——
它是**安全网**，不是日常路径。它的正确性由单测兜住（下面），不是靠"这次没触发"。

| 用例 | 钉住什么 |
|---|---|
| `test_search_all_keeps_fast_legs_and_drops_slow_one_at_deadline` | 预算 150ms + 慢腿 600ms：**必须 <0.55s 返回**、快腿结果保留、慢腿结果不出现、`overdue==1`、errors 里有 deadline |
| `test_search_all_normal_run_reports_no_overdue` | 正常跑必须有 `overdue==0` 且无 deadline 错误（防误报） |
| `test_net_search_surfaces_partial_leg_failure` | 结果非空但某腿失败时，模型可见输出里必须有「⚠ 部分源未返回」 |

### 18.6 顺手补的诚实缺口

`netops._search` 原来只在**整个池子全空**时才展示 `errors`。也就是说：`it` 腿超时、其它腿正常时，
模型看到的是干脆的 `ok`，完全不知道这一轮缺了 mdn/mslearn/hn 的结果——会误以为"这就是全部"。
现在结果非空时也会写一行证据：

```
⚠ 部分源未返回：searx.tech: deadline：主路 9000ms 预算内未返回（该腿结果已放弃）
```

### 18.7 诚实边界

- 预算只**截断**、不**加速**：它不能把 8s 的腿变快，只能保证"到点不再等"。
- 被放弃的腿线程仍在后台跑到自己的超时（拿不到结果，但占用一个线程/一次网络请求）。
- 截断可能降质：这正是 `overdue` 要暴露给模型的原因——看到 `overdue>0` 就该知道这批结果"少了几路源"。
- 后端还有其它未做的优化（mwmbl 12s 超时、apis 的引擎轮转），本轮**没有**逐个调参——
  理由同上：调单腿只是挪瓶颈，收益不明确且会丢召回。

### 18.8 复跑

```powershell
<slm2-root>\.venv\Scripts\python.exe data\probe_it_latency.py            # it 腿延迟分布（24 样本，~2 分钟）
<slm2-root>\.venv\Scripts\python.exe data\probe_leg_breakdown.py         # 逐腿拆解（总延迟被谁决定）
$env:DAH_SEARCH_CACHE='0'; <slm2-root>\.venv\Scripts\python.exe data\accept_search.py   # 8 查询 + deadline/overdue
```


## 19. payload 契约审计 + 非 IETF 规范目录（2026-11-23 第二轮）

### 19.1 契约审计：把「卡住时有没有下一步」变成可测的

`docs/KIT_CONTRACT.md` §3 早就写了规则：**`ok=false` 必须给 `next`**，`conclusion` 非空，
`ok` 是 bool。§9 甚至写了"断言 payload 形状"。但实际只有 `test_apk*` 几处局部断言
（全仓 14 处 `["next"]`），**没有任何一处覆盖全部 31 个 action**。

这一条比"少一个子命令"更伤：它发生在**每一次正常的参数错误**里——
模型拿到 `ok=false` 却没有下一步，只能瞎猜或者放弃。

修法是把覆盖审计（§15）升级成契约审计：同一批 181 条探针，除了判「实现有没有这个 sub」，
再按契约逐条核对 payload。两类缺陷分开报：

| 类别 | 含义 | 本轮结果 |
|---|---|---|
| 覆盖缺陷 | 注册表说有、实现没做 / 崩了 / 超时 | **0** |
| 契约缺陷 | payload 不合 §3（缺 next、conclusion 空、类型不对…） | **0** |

```
合计 181 行：ok=28 诚实失败=153 缺陷=0（覆盖 0 / 契约 0）
```

**153 条诚实失败全部带着真实 `next`**，这是有意义的结果而不是空转——
先验证过 `normalize_payload` **不会**替 handler 补一句 `next`（它只填空串），
所以这条检查查的是 handler 自己的行为。测试 `test_normalize_payload_does_not_invent_next`
就是钉这个前提的：哪天归一化器开始自动生成 next，那条断言会挂，提醒我们这项检查已经失去意义。

**审计脚本自己也被审了**（`tests/test_audit_coverage.py`，19 条）：
`classify()` 的三类判据（未实现/崩溃=缺陷、缺参数/需确认=诚实失败、模糊失败=要人看）、
`contract_violations()` 的 6 种坏 payload（缺 next、next 空白、ok 非 bool、conclusion 空、
key 非 list、data 非 dict）全部能被抓出来，`subs_of()` 的三种解析（注册表 / ACTION_DOC /
`apk*`·`elf*` 通配展开）也对。**判据判错方向比判不出更糟**——会把好工具判成坏、把坏工具放过去。

### 19.2 非 IETF 规范目录：`spec.resolve_known`

§14.9 遗留第 4 条写的是"IETF 标题检索只覆盖 IETF"。本轮补了**规范目录**，专治没有编号的规范
（WHATWG / W3C TR / TC39 / WebAssembly）。

先说为什么**不**沿用 IETF 那条路（HTTP 校验）：实测这些规范首页的响应时间差别极大，
`w3.org/TR/css-grid-1` 0.47s、`webassembly.github.io` 1.0s、`html.spec.whatwg.org` 2.5s、
`url.spec.whatwg.org` 4.5s、`tc39.es/ecma262` **7.4s**。逐个校验会把 9s 总预算吃光，
还让"问个规范"变成最慢的一次检索。

所以改成**固定目录 + 零网络**：

| 触发（正则，需配"规范/标准/spec/standard"） | 规范 URL | 标题 |
|---|---|---|
| `html spec/standard/living`、`whatwg html` | `html.spec.whatwg.org/multipage/` | HTML Standard |
| `dom spec/standard` | `w3.org/TR/dom/` | DOM Standard |
| `fetch spec/standard` | `fetch.spec.whatwg.org/` | Fetch Standard |
| `url spec/standard` | `url.spec.whatwg.org/` | URL Standard |
| `encoding spec/standard` | `encoding.spec.whatwg.org/` | Encoding Standard |
| `streams standard` | `streams.spec.whatwg.org/` | Streams Standard |
| `ecmascript`、`es20xx spec` | `tc39.es/ecma262/` | ECMAScript Language Specification |
| `webassembly`、`wasm` | `webassembly.github.io/spec/core/` | WebAssembly Core Specification |
| `css grid` / `css flex(box)` | `w3.org/TR/css-grid-1/` / `css-flexbox-1/` | CSS Grid / Flexbox Level 1 |
| `webidl` | `w3.org/TR/webidl/` | Web IDL Standard |
| `service worker` | `w3.org/TR/service-workers/` | Service Workers Nightly |

三条设计约束：

1. **必须有「要规范」的信号词**（`spec`/`standard`/`规范`/`标准`），否则不进目录——
   问 `css grid 怎么用` 要的是教程，不是规范全文。实测反例：`css grid 怎么用` → `[]`。
2. **例外：自我表意词**（`webidl`/`ecmascript`/`whatwg`/`tc39`）。这些词离开规范场景没人会提，
   所以它们自己就是信号：`webidl dictionary 定义` → Web IDL Standard（不需要额外关键词）。
3. **一次最多 2 条**；标题写死（不取页面标题）；snippet 里标 `_VERIFIED_ON = 2026-11-23`
   ——万一某个 URL 将来失效，能立刻看出最后一次验证是哪天。改这张表必须重新实测。
   命中标 `engines={"spec-catalog"}`、quality 0.9（比编号解析的 1.0 低一档：编号是算出来的，目录是查表来的）。

它进 `authority` 腿（位置先验 0.9），和编号解析同档——因为返回的**就是规范本体**。

### 19.3 效果：一次把"答对"和"变快"同时拿到的例子

```
Q: ecmascript spec 里 Proxy 的 trap 顺序
修前：12614ms  verdict=degenerate       （头名是 SO 的 ecmascript 6 泛问题）
修后： 2387ms  verdict=ok
  1. ECMAScript Language Specification                      tc39.es            [authority prior=1.00 +官方文档]
  2. RFC 9239 - Updates to ECMAScript Media Types           rfc-editor.org     [trusted]
  3. domenic/jsdom-proxy-benchmark · Benchmark for proxies   github.com         [api ghrepos]
  4. ECMAScript® 2026 Language Specification                262.ecma-international.org [homepage]
```

```
Q: WHATWG fetch standard 里 redirect 怎么处理
1960ms  verdict=ok
 1. Fetch Standard                                         fetch.spec.whatwg.org [authority prior=1.00 +官方文档]
```

`degenerate → ok` 是规范本体进池后的直接结果：它同时提高了覆盖率与定位词召回，
门禁因此不再判跑题。

### 19.4 顺手修掉的一个自伤 bug（本轮实测抓到的）

`ecmascript` 那个查询暴露了 §18 预算设计的一个洞：**自救腿没吃预算**。
当时的逻辑只判"剩余 ≥1.5s 就做定位词重查"，但没把剩余时间传下去，
而 `_locator_hits` 内部还会用默认超时并发问 mwmbl + 官方 API（各 8~12s）。
实测跑出 **12.6s**（主路 9s + 定位词 3s+）。

修法：把剩余预算当超时传进自救腿（`min(timeout, left_ms/1000)`），
改写腿的 mwmbl/marginalia 同样钳住。测试 `test_rescue_legs_get_clamped_timeout`
钉住"传下去的超时 ≤ 剩余预算"——实现能承诺的只有这一点（`_locator_hits` 本身不可中断）。

### 19.5 测试

```powershell
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_audit_coverage.py tests\test_search_spec.py tests\test_search_pipeline.py -o addopts="" -q
```

新增：审计自测 19 条（判据不被判错方向）、`resolve_known` 7 条（含"零网络"证明）、
目录集成 2 条、自救超时钳制 1 条。

### 19.6 诚实边界

- 契约审计**只覆盖能被无参调用的 25 个 action / 181 个子命令**。`deliver`/`verify`/`research`/
  `vision`/`computer`/`bridge` 这 6 个要真项目门禁 / 联网 / 外部 sidecar，跳过并在报告里写明理由。
- 规范目录是**手工表**（11 条）。新增规范要加一行并**重新实测可达性**；它不是爬虫，不做发现。
- 目录命中不会校验 URL 当前是否可达（用零网络换延迟）。所以 snippet 里那行校验日期是唯一的
  "新鲜度"信号——如果某条链接 404 了，看日期就知道该重测了。
- 契约检查只覆盖"形状"，覆盖不了"next 是否**有用**"（比如 `next` 写了"再试试"也算合规）。
  这一层只能靠人读 + `bench_trigger` 的口语样本间接约束。


## 20. 静默截断：让"少给了东西"这件事自己说出来（2026-11-23 第三轮）

### 20.1 治的是什么

工具组一直在"节约 token"，而节约的手段就是裁剪。裁剪本身没问题，**问题是不说**。
静默截断比缺功能更伤：模型会把"看到 24 条"当成"一共有 24 条"，然后基于残缺证据下结论。

这一轮把三处裁剪逐个查了一遍，**两处真有 bug**：

| 位置 | 病灶 | 后果 |
|---|---|---|
| `toolgroup._fit_text` | `key[:24]` / `evidence[:8]` 是**直接切片**，而"已省略"计数只统计"预算不够时 pop 掉的" | 40 条关键行只显示 24 条，**一行提示都没有** |
| `result.block`（27 个调用点） | `lines[:limit]` 同样直接切片，且负数 `limit` 会从**尾部**切 | `file sub=read` 读 200 行文件只显示十几行，零提示 |
| `toolgroup._write_log` | 超 200k 时把 `data` 换成 `<omitted N chars>` | ⚠️ 当时判为「本来就诚实，不动」；**2026-12-27 复盘推翻**：占位不带路径/不可回溯，与结果里的「完整内容见 log」自相矛盾（zaxiang 事故，见 §78） |

### 20.2 修法

**a) `_fit_text`：把条数上限的丢弃也算进"已省略"**

```python
raw_key = [str(i) for i in payload.get("key") or []]
key = [_clip(i, 200) for i in raw_key][:_MAX_KEY_LINES]
omitted_key = max(0, len(raw_key) - len(key))     # ← 新增：上限切掉的也计数
```

条数上限提成命名常量 `_MAX_KEY_LINES = 24` / `_MAX_EVIDENCE_LINES = 8`（原来是散在代码里的魔法数字）。
另外补了一个兜底：砍到只剩结论+log 仍超预算时（长 log 路径会把最小文本顶出预算），
末尾加 `…（已到预算上限，仍有内容未展示；完整内容见 log，或加大 budget_tokens）`——
**宁可贵几个 token，也不让模型把压缩过的结论当完整结论**。

实测（40 条关键行 + 15 条证据，预算 4000）：

```
· 关键行 23
  …（另有 16 行关键信息已省略）          ← 修前完全没有这一行
证据：证据 0；…；证据 7
  …（另有 7 条证据已省略）              ← 修前完全没有这一行
```

**b) `result.block`：集中在一处补省略行（27 个调用点一次覆盖）**

```python
def block(text, limit=12, width=100, *, mark=True):
    ...
    limit = max(0, int(limit))            # 负数按 0：早先 [:负数] 是从尾部切
    dropped = max(0, len(lines) - limit)
    out = [clip(line, width) for line in lines[:limit]]
    if mark and dropped:
        out.append(f"…（另有 {dropped} 行已省略，完整内容见 log 或加大 budget_tokens）")
    return out
```

为什么改在这里而不是 27 个调用点：逐个改必然漏，而这一层是唯一的公共出口。
已先验证过**没有任何调用方拿 `len(block(...))` 做计数**（全仓扫了一遍），所以补一行是安全的。
两个**已经自己报告省略**的调用方（`docops` 的 docx 段落 / PDF 文本流）传 `mark=False`，避免重复提示。

实测 `file sub=read` 读 200 行文件：

```
结论：读了 data\_tmp_long.txt（5978 字符, utf-8）：共 200 行，本次显示第 1-60 行（60 行）…
关键：
· 第 0 行：…
· 第 12 行：…
· …（另有 47 行已省略，完整内容见 log 或加大 budget_tokens）      ← 新增
```

### 20.3 测试

| 用例 | 钉住什么 |
|---|---|
| `test_fit_text_reports_items_dropped_by_line_caps` | 40 条关键行/15 条证据 → 必须出现"另有 16 行""另有 7 条" |
| `test_fit_text_no_omission_notice_when_within_caps` | 没超上限时不许乱报（**假警报一样有害**） |
| `test_fit_text_marks_budget_overrun_instead_of_silently_exceeding` | 长 log 路径顶出预算时必须标"已到预算上限"，且 log 行永不被删 |
| `test_fit_text_normal_case_never_claims_overrun` | 正常情况不许出现"已到预算上限"，且裁剪后确实 ≤ 预算 |

```powershell
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_toolgroup.py tests\test_kit_text.py tests\test_kit_data.py tests\test_kit_readpage.py tests\test_kit_integration.py tests\test_kit_contract.py -o addopts="" -q
```

### 20.4 诚实边界

- 截断的**计数**现在是准的，但"截断后模型是否够用"取决于预算本身；加大 `budget_tokens` 才是根治。
- `block()` 补的省略行会**多占 1 行 key 配额**，让极端预算下显示的行数少 1 行——这是拿"知道有省略"
  换"多显示 1 行"，故意的取舍。
- 还有一类静默损失没处理：单个条目内部被 `clip()` 截断时只有"…"，**不告诉模型少了多少字符**。
  对一行摘要来说这个信息量不值得多花 token（行级省略已经足够提示"这里不完整"），故保留现状。


## 21. 参数面：从「模型自己猜参数名」到「可查 + 传错会说」（2026-11-23 第四轮）

### 21.1 治的是什么

模型调用工具的第一道坎不是能力，是**参数名**。这轮从真实调用账本（`data/toolgroup_logs/calls.jsonl`，
7616 次调用）出发，再逐个探针验证，挖出两个洞：

| 洞 | 证据 | 后果 |
|---|---|---|
| `Sub.args` 写了参数面，但 `kit.sub_table()` **只拼 `name：when`，把 `args` 丢了** | `dah_help query=file` 里 16 个子命令一个参数名都不显示 | 模型只能猜；猜错没人纠正 |
| 参数名写错时 **handler 读不到 → 静默按默认值执行** | `file sub=read path=README.md max_lines=5` → `ok=true`，但按默认渲染 **60 行**（要的 5 行） | 结果"看着成功"却不是模型要的（和 §20 同族的隐蔽失败） |

关键发现：`Sub.args` 并不是没维护——**92 个子命令 100% 填了**，格式也基本统一
（`path, start?, lines?`，`?` = 可选）。也就是说**参数面早就存在，只是从来没被展示、也没被任何逻辑用过**。
这轮把它接进"发现链路"，并补上"传错会说出来"。

### 21.2 修法

**a) 把 `Sub.args` 变成可解析的参数面（`dah/kit/spec.py`）**

```python
PARAM_TOKEN_RE = re.compile(r"^([a-z][a-z0-9_]{0,23})(\?)?$")     # 名字 + 可选标记

class Sub:
    @property
    def params(self) -> tuple[tuple[str, bool], ...]:   # (名字, 是否可选)
    @property
    def param_names(self) -> tuple[str, ...]:
    def params_text(self) -> str:                        # 紧凑展示，省逗号后的空格
    def label(self) -> str:                              # read（path,start?,lines?）
    def validate_args(self) -> list[str]:                # 格式自检（空 token / 非法 token / 重复）
```

`Spec.validate()` 逐子命令调用 `validate_args()`，所以**格式漂移会被契约测试抓住**（真跑过：
`—` 占位 2 处、`box/x,y,w,h` 分组写法 1 处被立刻点名，已规范成 `""` 与 `box?, x?, y?, w?, h?`）。

另加 `Spec.arg_words`（家族级 `url|urls?, query?` → `url/urls/query`），用于让模型拿参数名反查家族。

**b) help 显示参数面 + 按参数名反查（`kit.sub_table` / `toolgroup._act_help`）**

`dah_help query=lines`（模型只知道参数名，不知道属于哪个 action）：

```
结论：DAH 工具组 31 个 action（筛=lines，命中 2 行子命令明细）
关键：
· 命中子命令（跨 2 个家族，共 2 个）：
· file.read（path,start?,lines?）：读文本文件（编码自适应/可分段）
· text.lines（text,op?,pattern?）：去重/排序/筛选/截取/合并行
```

**c) 信号强度分级——弱信号不许压过强信号**

第一版把"子命令命中"一律当答案，结果 `dah_help query=代码` 命中了 `text.extract` 的说明
"抽取…**代码**块"，把真正的 `code` 整个挤掉：模型问"代码"却被告知去用文本抽取，**比不回答更糟**。
改成四级：

| 级 | 命中方式 | 处理 |
|---|---|---|
| 1 | 精确等于家族名 | 该族全部子命令（最强） |
| 2 | 精确等于子命令名 / 子命令级参数名 | 只列命中的子命令（可跨家族，≤8 行 + 明写剩余） |
| 3 | 精确等于家族级参数名 | 该族全部子命令 |
| 4 | 只出现在说明文字里 | 交回 action 级明细（弱信号不当答案） |

同时两处去噪/防爆：精确命中家族时**去掉重复的族级 args 行**（子命令参数面已覆盖它）；
命中子命令时**不再铺 action 级行**（否则 `text`/`limit` 这类通用词会命中全部 31 个 action，
31 行把预算挤爆、反而把参数面顶出去）。

实测各家族 help（默认 budget=600，全部子命令都显示得下）：

| 家族 | 子命令 | token | 显示 |
|---|---|---|---|
| file | 16 | 414 | 16/16 |
| text | 10 | 325 | 10/10 |
| data | 9 | 337 | 9/9 |
| net | 8 | 325 | 8/8 |
| sys | 9 | 280 | 9/9 |
| time | 7 | 274 | 7/7 |
| media / doc / store / report / flow | 8/8/8/6/3 | 290/278/266/288/215 | 全显示 |

（`query=file` 改前 578 tokens 且只显示 14/16；改后 414 tokens 显示 16/16。）

**d) 「传了但没被读」的诚实提示（`toolgroup._TrackedParams`）**

不改任何现有语义：在 `dispatch` 里把 `params` 包一层记录"哪些键被真读过"的 dict 子类，
handler 照常跑；跑完比对"给了什么"与"读了什么"。

```python
class _TrackedParams(dict):
    # get/__getitem__/__contains__/setdefault/pop → 记已读
    # keys/items/values/__iter__（整包遍历）→ 记 read_all，此后**不判定任何键未使用**
```

提示**只在能给出相近参数名时才说**（高精度优先）：

```
· 提示：参数 max_lines 未被读取，可能想用 lines
```

候选集 = **本 sub 声明的参数名** ∪ **实际被读到的参数名**。前者让 `max_lines→lines` 在
handler 根本没读 `lines` 时也能对上；后者把合法别名算进来（`algo`/`algorithm` 都是真别名，
所以 `alogrithm` 会提示到 `algorithm`，而 `q`/`file`/`expr` 这类真被读过的别名**一律不提示**）。

三个刻意的设计取舍：

1. **只报"有相近候选"的**：纯无关参数（`zombie`）不提示。因为按"没被读"报警会有两类**误报**来源——
   `netops` 的 `small_params = dict(params)` 与 `dataops` 的 `{**params, **params_rows}` 会把 params
   复制出去，复制品上的读取追踪不到。误报会教模型学错，所以宁可漏报。
2. **整包遍历即放弃判定**：任何 `keys()/items()/values()/迭代/{**params}` 之后 `read_all=True`，
   一律不提示。
3. **提示放在 key 最前面**：预算从尾部砍关键行，提示被砍掉等于没提示（沿用 §20 的原则）。

### 21.3 测试与门禁

新增 `tests/test_param_surface.py`（**55 条**），以及**默认验收门禁** `data/audit_params.py`（第 10/10 项）。

| 用例组 | 钉住什么 |
|---|---|
| 解析 `test_sub_params_parses_required_and_optional` / `..._empty_means_no_args` | `?` 区分必需/可选；空声明 = 无参数（不显示成 `（）`） |
| 格式 `test_sub_validate_args_rejects_bad_declarations`（6 组参数） | `box/x`、`—`、`path,,lines`、`Path`、尾逗号都必须被点名 |
| 真实数据 `test_all_registered_subs_declare_parseable_args` / `test_no_family_declares_empty_sub_args_placeholder` | 92 个子命令全部可解析、无占位符、无重复 |
| 发现 `test_help_family_query_shows_all_subs_within_budget`（11 家族） | 每族全部子命令都显示、≤600 tokens、且不许再报"另有" |
| 反查 `test_help_finds_family_by_param_name`（6 个参数名） | `lines/depth/algo/jsonpath/timeout/confirm` 都能反查到具体子命令 |
| 弱信号 `test_help_weak_prose_match_does_not_hide_the_real_action`（4 组）/ `..._prose_only_match_does_not_fall_back_to_all_actions` | `代码`→`code` 不许被"代码块"挤掉；`代码块` 不许退化成 31 行全量 |
| 追踪 `test_tracked_params_records_reads` / `..._bulk_iteration_disables_judgement`（5 种遍历）/ `..._peek_does_not_mark` | 读要记、整包遍历要放弃判定、`peek` 不能算读 |
| 提示精度 `test_notice_for_misspelled_param` / `test_no_notice_for_correct_alias_or_unrelated_params`（3 组） | 真笔误要提示；正确参数/合法别名/无关参数一律不提示 |
| 提示纪律 `test_notice_is_first_key_line` / `test_notice_caps_number_of_named_params` / `test_notice_never_invents_param_names` | 必须在第一条关键行、最多点名 2 个、只能建议真实存在的参数名 |
| 无噪音 `test_no_notice_for_plumbing_keys` / `test_no_notice_without_params` | `sub`/`workspace` 不算参数错；无参数时不产生提示 |

```powershell
<slm2-root>\.venv\Scripts\python.exe data\audit_params.py                    # 三段审计，0 缺陷 / exit 0
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_param_surface.py -o addopts="" -q   # 55 passed
```

本轮最终状态：

| 项目 | 结果 |
|---|---|
| 全量测试 | **2336 passed / 1 xpassed**（214.92s；本轮净增 55 条：round 17 是 2281） |
| 参数面审计 | 声明面 92 子命令 0 缺陷；发现面 11 家族 + 8 参数名探针 0 缺陷；诚实面 8 探针 0 缺陷 |
| 子命令覆盖 + 契约审计 | 181 行、缺陷 0（覆盖 0 / 契约 0） |
| 路由命中率 | 46/46（1.0000，门槛 0.93），平均 0.62ms |
| 验收 `acceptance_v02 --skip-pytest` | `hard_ok=True`、**10/10 PASS**、真实 exit 0 |

### 21.4 诚实边界

- `Sub.args` 是**手写声明**，它和实现的一致性只由"提示"间接暴露：某子命令声明了 `lines` 但实现
  根本没读 `lines`，help 会照旧展示 `lines`（这时模型传 `lines` 不会得到提示，因为"已读"为准——
  但**参数确实没生效**）。这一格没有静态检测手段（要真调用每个 sub 才能知道），属已知缺口。
- 追踪精度受"params 有没有被复制"影响：`netops`/`dataops` 各有一处复制（见 21.2.d），
  复制之后的读取追踪不到 → 只会**漏报**，不会误报。
- 提示只在"能给出相近参数名"时出现，所以**完全不沾边的错名（`fname` 想要 `path`）不会提示**。
  靠 `difflib` 的字符串相似度，`max_lines→lines`(0.71)、`deep→depth`(0.80)、`alogrithm→algorithm`(0.93)
  能抓到，语义相近但字面差得远的抓不到。
- `dah_help` 仍是"每族一屏"的信息量上限：跨 7 个家族命中（`limit`）时只列前 8 行 + 明写剩余，
  想看全得换更具体的词。

## 22. flow 编排的静默失败：变量接不上、步骤内参数笔误（2026-11-23 第五轮）

### 22.1 治的是什么

`flow` 是「省 token 的大杀器」——一次调用跑 ≤12 步，中间结果不进上下文。但它同时是
**静默失败的放大器**：任何一步悄悄出错，都会被后面几步继续用下去。这轮按"模型最容易写错什么"
逐个探针，挖到一个最坏的形态：

```python
{"sub":"run","steps":[
  {"action":"text","sub":"stats","text":"abc","name":"s"},        # ← out 写成了 name
  {"action":"text","sub":"stats","text":"${s.conclusion}"}]}      # ← s 从未导出
```

修前的结果：

```
DAH[flow] ok 0.0s budget=900
结论：2 步全部完成（失败 0 步，0.00s）
关键：
· 末步：文本 15 字符 / 1 行 / 2 个词      ← 15 = 字面量 "${s.conclusion}" 的字符数
```

即：占位符**原样保留**，第二步把字符串 `${s.conclusion}` 当普通文本算了个字符数，
返回 `ok` 与一个"看着完全正常"的错结果。`_replace_var` 的注释写着"原样保留（便于排查）"，
但**调用方从不告诉模型** —— 所以"便于排查"从未发生过。

### 22.2 修法

**a) 未解析的占位符必须报出来（`run`）**

`_substitute` / `_replace_var` 增加 `missing` 收集器，记 `(全名, 头部是否在作用域)`。
原样保留字面量的行为**不变**（改了会破坏"部分可用"的场景），但跑完必须说：

```
结论：2 步全部完成（失败 0 步，0.00s）；有 1 条警告，结果可能不可信（见关键区）
关键：
· ⚠ 第 2 步的 ${s.conclusion} 没有来源（这一步之前导出的变量：（无））→ 已按字面量使用，结果不可信
· 第 1 步 … 第 2 步 …
下一步：修掉警告里点名的问题（变量名/参数名）后重跑，当前结果不可信
```

两种原因分开说，因为修法完全不同：

| 情况 | 判定 | 措辞 |
|---|---|---|
| 变量名从未导出 | 头名不在作用域 | `没有来源（这一步之前导出的变量：…）` |
| 导出了但没这个字段 | 头名在作用域、路径取不到 | `取不到该字段（变量导出了但没有这个路径）` |

警告放在**第一条关键行**（预算从尾部砍，砍掉等于没警告——沿用 §20 的原则），
同时写进 `data.warnings`（log 可查、下游可消费）。

**b) `plan` 变成真正的零成本预演**

`plan` 原本只描述步骤。既然它自称「预演（只校验结构，不执行）」，就该在**不花任何执行成本**
的前提下抓出接不上的变量——静态扫描每步参数里的占位符，只判断"头名是否在前面步骤的 `out` 里"：

```
结论：预演发现 1 处变量接不上（2 步，共 3 个参数）
· ⚠ 第 2 步用到的 ${a} 在前面没有 out 导出它（此前导出：（无））→ run 时会被当字面量，结果不可信
下一步：若是笔误：给上游步骤加 "out":"名字"，或把占位符改成真实导出的名字，再跑 plan 复核；
       若本来就要把 ${...} 原样传给下游（如 shell 变量）：忽略这条，直接 sub=run
```

`next` 刻意给了**两条出路**：`echo ${HOME}` 这类文本本来就该原样传给下游，
只给"改名字"的修法会误导模型。前向引用（用了后面才导出的变量）同样会被抓出来。

**c) 把「传了但没被读」下沉到 kit 层，flow 每一步都享受**

上一轮（§21）的 `_TrackedParams` 原本住在 `toolgroup.py`，只在**顶层调用**生效。
flow 的每一步走的是 `_execute_payload`（绕过 `dispatch`），所以**步骤内的参数笔误没人管**。
这轮把它抽成 `dah/kit/track.py`（`TrackedParams` + `candidates` + `unused` + `notice`），
toolgroup 与 flowops 共用同一份实现：

```
· ⚠ 第 1 步 参数 max_lines 未被读取，可能想用 lines
```

`notice()` 多了个 `prefix` 参数，flow 用它写成「第 N 步 参数 …」（12 步里不点号没法修）；
toolgroup 保持原样（`tg._TrackedParams is track.TrackedParams`，契约测试钉住"只有一份实现"）。

### 22.3 测试与门禁

新增 `tests/test_flow_warnings.py`（**24 条**）；`data/audit_params.py` 增加第 4 段
「flow 健康面」，进默认验收门禁。

| 用例组 | 钉住什么 |
|---|---|
| 未解析变量 5 条 | 必须报出来、点名变量与步号、写清"没有来源"与"（无）"、结论写"不可信"、`next` 指向修法 |
| 两种原因区分 | 「没有来源」与「取不到该字段」不许混用 |
| 警告位置 | 必须是**第一条关键行**（`test_warnings_are_first_key_lines`） |
| 无假警报 | 全部解析成功时 `⚠` 一个都不许有、不许出现"不可信" |
| 步骤内笔误 2 条 | 要带步号 + 给正确参数名；正确参数不报警 |
| `plan` 预演 6 条 | 能接上要通过、接不上要失败、前向引用要抓、深路径不许乱判、`next` 要覆盖"原样传"、裸 `$a` 也认 |
| track 6 条 | `unused` 分流、`read_all` 一律不判、`prefix` 生效、管道字段不报、两个入口共用同一类 |
| 向后兼容 2 条 | `_substitute`/`_replace_var` 不传 `missing` 时行为不变 |

```powershell
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_flow_warnings.py -o addopts="" -q   # 24 passed
<slm2-root>\.venv\Scripts\python.exe data\audit_params.py                                     # 4 段审计，0 缺陷 / exit 0
```

本轮最终状态：

| 项目 | 结果 |
|---|---|
| 全量测试 | **2360 passed / 1 xpassed**（237.10s；本轮净增 24 条：round 18 是 2336） |
| 参数面 + flow 健康审计 | 声明面 92 子命令 0 缺陷 / 发现面 11 家族 + 8 探针 0 缺陷 / 诚实面 8 探针 0 缺陷 / flow 健康面 4 类 0 缺陷 |
| 子命令覆盖 + 契约审计 | 181 行、缺陷 0（覆盖 0 / 契约 0） |
| 验收 `acceptance_v02 --skip-pytest` | `hard_ok=True`、**10/10 PASS**、真实 exit 0 |
| 全仓完整性 | 247 文件 0 BOM / 0 非 UTF-8 / 0 乱码 / 0 语法错 |

### 22.4 诚实边界

- **`plan` 只静态判"头名有没有导出"，判不了路径对不对**：`${a.data.rows}` 里的 `rows`
  得真跑才知道有没有。这类只能在 `run` 时按"取不到该字段"报出来。
- **`plan` 会对"本来想原样传的 `${...}`"报失败**（如 shell 变量）。这是刻意取舍：`plan` 阶段
  什么都没执行，判失败不浪费任何成本，而 `next` 已给出"忽略这条，直接 sub=run"的出路。
  `run` 阶段则只警告不失败——因为工作已经做完了，失败会让结果白丢。
- **步骤顶层未知字段会被当成参数**（`_steps` 的宽松设计，为省 token），所以 `out` 写成 `name`
  时它变成 `text.stats` 的一个哑参数。目前靠"变量没有来源"这条警告间接暴露；
  没有直接提示「`name` 可能想用 `out`」，因为两者字面不相似（`difflib` 抓不到语义混淆）。
- `run` 的警告是**按步累积**的（一步多条就多行）。极端情况下（12 步全错）警告会占满预算是
  有意为之：这种情况本来就不该继续看结果。

## 23. 「跑测试」这件事本身是坏的：三处静默 + 一处版本漂移（2026-11-23 第六轮）

### 23.1 起因：我自己没在用工具组

这一轮的起点很尴尬：我（Lead）整个会话都在用 `pwsh` 跑 pytest，而 `mcp__dah__dah` 就挂在
工具表里。用户的规则写的是「需要工具时优先调 DAH」，而 `code sub=test` 正是"跑测试"这个
最高频动作的现成能力。于是这轮先**真的走 MCP 路径**去干活，一调就撞出四个问题。

### 23.2 四个问题（都是实测，不是假想）

**① `paths` 被静默忽略，于是跑全量**

```python
{"action":"code","params":{"sub":"test","workspace":"<repo-root>",
                           "paths":["tests/test_flow_warnings.py"]}}
```

`dah_help query=code` 明确写着 `paths?`，但实现读的是 **`target`**：

```python
result = codeops.run_tests(root, target=full._as_text(params.get("target")) or "tests", ...)
```

`paths` 就这么被丢了 → 跑全量（本仓 ≈4 分钟）→ 撞死默认 120s 超时。**和 §21 同族的洞**：
文档声明了一个参数名，实现读的是另一个，而且悄无声息。
（上一轮的 `_param_notice` 也抓不到它：`code` 是**老 action**，没有 `Sub` 声明，
候选集里没有 `target`，`paths` vs `target` 的相似度又太低。）

**② 默认超时 120s 比真实套件短**

修前默认 120s、上限 900s。很多仓的全量套件 >120s，于是"跑测试"这个最常用动作**默认必失败**。
超时那一刻模型拿到的只有一行 `结论：code(test) 失败：timeout` + 一串点，没有任何可行动信息。

**③ 双 `-q` 把摘要吃掉 → `passed=None`，而结论还宣称"通过"**

`run_tests` 拼的命令是 `pytest <target> -q --no-header -p no:cacheprovider`，而**项目
`pyproject.toml` 里往往也写着 `addopts = "-q"`** → 实际等价 `-qq` → pytest **连摘要行都不打印**：

```
........................                                                 [100%]
```

于是 `_parse_pytest_counts` 拿到 `passed=None`，而 `ok = (returncode == 0)` 又是 True，
结论就成了 `跑测试通过（passed=None）` —— **既没数，又像成功**。修复前实测对照：

```
项目 addopts="-q"（真实场景）→ 只有点，passed=None
加 -o addopts=""        → 24 passed in 0.21s
```

**④ 常驻 MCP 服务持有旧代码（版本漂移）**

`mcp__dah__dah` 不是每次调用都起进程，而是 DSH 拉起的**常驻 stdio 服务**。
实测本机：`PID 24552, python -m dah.toolgroup, StartTime 19:24`。
也就是说这一晚所有源码改动（§21/§22/§23）在磁盘上，**进程里还是 19:24 那版**。
工具照常返回 `ok=true`，**没有任何迹象表明你调的是旧代码**——这比报错更糟：
以为修好了，实际反复调老版本，然后"修"一个已经修好的问题。

### 23.3 修法

**a) `paths`/`target`/`path` 都认，且支持列表**

```python
raw_paths = params.get("paths")
if isinstance(raw_paths, str):      # "a.py, b.py" 这种写法也认（模型常这么写）
    targets = [item for item in raw_paths.replace(",", " ").split() if item]
elif isinstance(raw_paths, list):
    targets = [str(item) for item in raw_paths if str(item).strip()]
...
if not targets: targets = ["tests"]
```

`codeops.run_tests` 的 `target` 类型放宽成 `str | Sequence[str]`，**每个**目标都过
`resolve_in_root` 安全校验（不能只看第一个），再全部作为 pytest 位置参数。
列表形态的价值：只跑刚改过的两个文件从 4 分钟降到 3 秒。

**b) 默认超时 120 → 300s，且超时要说人话**

```
结论：测试没跑完：10s 被超时中断（timeout=10s），没有拿到任何计数——不能当成通过，也不能当成失败
下一步：两条路：① paths=["tests/test_x.py"] 只跑相关文件（秒级）；② timeout 加大（当前 10s，最大 900s）。超时结果不能当通过
```

结论里刻意区分**三种状态**：通过（有计数）／跑完但没过（有计数 + FAILED 行）／**没跑完**
（无计数，什么都不能下结论）。第三种最容易骗人，所以它绝不能写"失败"。

**c) 计数主来源改成 `--junit-xml`（与 verbosity 无关）**

```python
cmd.append(f"--junit-xml={junit_path}")      # pytest 自己写的结构化结果
counts = _parse_junit_counts(junit_path)     # 主来源
counts_source = "junit-xml"
if counts["passed"] is None:                 # 兜底：退回文本摘要
    counts = _parse_pytest_counts(output)
    counts_source = "text"
```

XML 里 `tests/failures/errors/skipped` 四个属性直接给出准确计数，`-q`/`-qq`/`-v` 都不影响。
实测同一个项目：

```
修前：{'passed': None, 'note': 'pytest 摘要解析不到（输出格式异常）'}
修后：{'passed': 24, 'failed': 0, 'errors': 0, 'skipped': 0, 'counts_source': 'junit-xml', 'note': ''}
```

返回体新增 `skipped` 与 `counts_source`；`counts_source == "text"` 时结果里会多一行提醒
「要是摘要被 -qq 吃掉，数字可能不准」。临时 XML 用完即删。

**d) 构建新鲜度：`dah/freshness.py`**

import 时记下"进程里这一版"的源码快照（`dah/**/*.py` 的最大 mtime），
调用时比对磁盘；**只在磁盘更新时才报 stale**，并说清两件事：

```
⚠ 代码比进程新：磁盘上有 11 个源文件在进程加载后被改过（进程加载于 2026-11-23 22:20:12，
  磁盘最新 2026-11-23 23:20:12 / toolgroup.py）→ 当前运行的是旧代码，改过的逻辑尚未生效；
  重启 DSH（或该 MCP 服务）后才生效
```

摆放位置刻意分开：`capability` **常显**（状态一句话），`dah_help` **只在 stale 时**追加
（help 调得频繁，非 stale 时不该占 token）。结果按 30s TTL 缓存（stat 全包约 1ms，
不值得每次调用都付，也不能永远不查）。

### 23.4 测试与门禁

新增 `tests/test_code_test_freshness.py`（**18 条**）；`data/audit_params.py` 增加第 5 段
「code(test) 计数面」，进默认验收门禁（整段审计实测 844ms）。

| 用例组 | 钉住什么 |
|---|---|
| 多目标 2 条 | 列表转成多个 pytest 位置参数；**每个**目标都过 escapes-root 校验 |
| junit 计数 3 条 | 计数来自 `junit-xml`；XML 缺失时静默退回文本；失败数在双静默下也准 |
| **双 -q 回归** | 项目 `addopts="-q"` + 我们的 `-q` → `passed` 仍必须是真实数字 |
| paths 生效 4 条 | 列表 / 逗号串 / 老 `target` 都认；结果里显示真实目标与用例数 |
| 超时 1 条 | 结论写「没跑完 / 不能当成通过」，下一步给「只跑相关文件 / 加大 timeout」两条路 |
| 成功结论 1 条 | 通过时必须给真实数字，且不许出现 `passed=None` |
| 新鲜度 6 条 | 本进程不 stale / 拨回加载时刻要 stale 且数得出更新文件数 / 提示要写「旧代码 + 重启」 / TTL 缓存生效 / capability 常显 / 非 stale 时 help 干净 |

```powershell
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_code_test_freshness.py -o addopts="" -q   # 18 passed
<slm2-root>\.venv\Scripts\python.exe data\audit_params.py                                          # 5 段审计，0 缺陷 / exit 0（844ms）
```

本轮最终状态：

| 项目 | 结果 |
|---|---|
| 全量测试 | **2378 passed / 1 xpassed**（290.86s；本轮净增 18 条：round 19 是 2360） |
| 参数面 + flow + code(test) 审计 | 5 段全 0 缺陷（声明 92 子命令 / 发现 19 探针 / 诚实 8 探针 / flow 4 类 / code(test) 双 -q 场景） |
| 子命令覆盖 + 契约审计 | 181 行、缺陷 0（覆盖 0 / 契约 0） |
| 验收 `acceptance_v02 --skip-pytest` | `hard_ok=True`、**10/10 PASS**、真实 exit 0 |
| 全仓完整性 | 249 文件 0 BOM / 0 非 UTF-8 / 0 乱码 / 0 语法错 |

### 23.5 诚实边界（重要：这轮的改动在常驻服务里还没生效）

- **本轮与上两轮的修复目前只落盘，未进入常驻 MCP 进程。** 实测调用 `capability` 没有
  「代码状态」行，说明 `mcp__dah__dah` 仍在跑 19:24 那版代码。**要让它们生效必须重启 DSH
  （或重启该 MCP 服务）**。我没有去 kill PID 24552：那会直接切断本会话的工具通道，
  属于拿可用性换"验证"的坏交易。所以本轮所有验证都走**进程内路径**（pytest / 直接 import），
  而不是 MCP 路径——这一点必须说清，否则就是"声称已验证但验的是旧代码"。
- 新鲜度判据是 **mtime**，故意做得保守：`git checkout`/复制/时区异常都可能让 mtime 变新而
  实际逻辑没变（报 stale 属"多报"而非漏报）；反过来 `stale=false` 也只说明"磁盘不比进程新"，
  **不等于逻辑正确**。它回答的是"我加载的是哪一版"，不是"我这一版对不对"。
- `--junit-xml` 依赖 pytest 的 junit 插件（内建）。若项目用 `-p no:junitxml` 之类禁掉它，
  会退回文本解析并在结果里标注 `counts_source=text`——那时双 `-q` 场景仍会数不出，
  只是**这次会说清原因**，不再假装成功。
- 超时默认抬到 300s 是权衡：更长的默认值意味着更久的阻塞等待。真正的效率来自 `paths`
  只跑相关文件，超时值只是兜底。

## 24. 传输层验收 + 失败原因可复盘（2026-11-23 第七轮）

### 24.1 治的是什么

第 23 轮结束时留下一个**验证缺口**：所有 e2e 脚本都是**进程内**调 `build_server()`，
验的是对象行为，而 DSH 真正对话的是另一个进程（`python -m dah.toolgroup`）。
于是"改了源码、还没重启 DSH"这段时间，我手里其实**没有任何真实验收手段**——
只能靠进程内测试推断"重启后应该没问题"。

另外 `calls.jsonl` 只有 `{ts, action, ok, latency_ms, est_tokens, budget_tokens}`，
**没有失败原因**。后果：`decode` 失败率 32%、`media` 39% 这种数字挂在账本上很久，
但"到底卡在什么上"只能翻当轮那 200 个会轮转的 log——跨轮复盘不可能。

### 24.2 修法

**a) 真子进程走真 stdio：`data/e2e_mcp_stdio.py`（进默认验收，第 11 项）**

用 `subprocess` 起 `python -m dah.toolgroup`，按真实协议说话：一行一条 UTF-8 JSON、
`initialize` → `notifications/initialized` → `tools/list` → 多次 `tools/call`。
它覆盖进程内测试**看不见**的四类问题：

| 类别 | 具体验什么 |
|---|---|
| 入口/打包 | `python -m dah.toolgroup` 能不能起来（相对导入、`__main__`、UTF-8 初始化） |
| stdio 框架 | 一行一条 JSON、写后必须 flush（不 flush 客户端会永久阻塞） |
| 单块输出契约 | `tools/call` 回的是**一个** text content，不是内部 payload dict，也不带 `structuredContent` |
| 真实预算 | `budget_tokens=200` 时结果确实更短；schema 仍 ≤1600 字节（实测 1420） |

再加两条"韧性"断言：未知 action 要回**可读失败**而不是崩溃；坏请求之后服务仍然可用。

**这个脚本自己抓到了我的一个协议误解**：`tools/call` 的参数在 **`arguments`** 里，
不在 `params` 里。我第一版写成 `{"name":"dah","params":{...}}` → 全部落到空参数分支，
返回 `DAH[help] fail 需要 action 或 task`。进程内测试永远不会暴露这件事，
因为它直接调 `dispatch(args)` 根本不经过协议层。**这正是加传输层测试的理由。**

**b) 账本记归一化失败原因**

```python
_REASON_PATTERNS = (
    (re.compile(r"[A-Za-z]:[\\/][^\s，；、)）」']*"), "<PATH>"),   # 连盘符一起吃掉
    (re.compile(r"(?<![\w<])/(?:[\w.\-]+/)+[\w.\-]*"), "<PATH>"),  # posix 绝对路径
    (re.compile(r"pytest-[\w\-]+"), "<TMP>"),
    (re.compile(r"\d{4,}"), "<N>"),
    (re.compile(r"0x[0-9a-fA-F]+"), "<HEX>"),
    ...
)
```

三条设计取舍：

1. **只在失败时写** `reason`：成功时多一个字段对复盘没价值，却要付每行的存储/读取成本；
2. **必须归一化**：不归一化的话路径/临时目录/nodeid 一变就是"新原因"，聚类等于没做；
3. **只削实例细节，保留报错关键信息**：`apk-dex-find 需要 params.query（…）` 原样保留，
   否则原因记了也没用。长度上限 60 字。

**c) `data/analyze_calls.py` 从"失败率统计"升级成"往哪修"**

```
=== 失败原因排行（样本 6 条；另有 0 条早期记录无 reason）
     3  █████████·········  文件不存在：<PATH>
     3  █████████·········  APK 操作需要文件路径（params.path）

=== 每个 action 的头号失败原因
  file            3 × 文件不存在：<PATH>
  decode          3 × APK 操作需要文件路径（params.path）
```

支持 `--since` / `--action` / `--log`，并**如实显示有多少行缺 reason**——
这个字段是第 21 轮才有的，早期 1586 条失败没有它，不能假装样本完整。

### 24.3 我自己写的代码被自己的测试抓住

归一化第一版写的是 `[A-Za-z]:\\...`（只匹配反斜杠），于是在本机（Windows 主平台）上：

```
"文件不存在：E:/nope/a.txt" → "文件不存在：E:<PATH>"
"文件不存在：C:/other/b.txt" → "文件不存在：C:<PATH>"
```

**盘符活了下来**，同类失败被切成三条（`E:`/`C:`/`D:` 各一条），聚类完全失效。
改成 `[A-Za-z]:[\\/]` 把盘符一起吃掉才修好。这个 bug 是 `test_same_class_of_failure_normalizes_identically`
抓到的——如果我当时只写了"看起来对"的归一化而不写"同类必须相同"的断言，它会一直躺着。

### 24.4 测试与门禁

新增 `tests/test_call_ledger.py`（**15 条**）；`data/e2e_mcp_stdio.py` 进默认验收（第 11 项，
实测 0.6s）；`data/audit_reason.py` 7 段独立审计。

| 用例组 | 钉住什么 |
|---|---|
| 归一化 5 条（参数化） | 路径/临时目录/hex/长数字必须换占位符；报错关键信息必须保留；长度 ≤60；空白折叠 |
| **同类必须相同** | 三种盘符 + 三个不同文件名 → 必须归一出**一条**（这条抓到了真 bug） |
| 账本行为 7 条 | 成功不写 reason；失败写且已归一化；同类聚成一条；原有字段不丢；结论为空时退到 key/next；一行一个 JSON |

本轮最终状态：

| 项目 | 结果 |
|---|---|
| 全量测试 | **2393 passed / 1 xpassed**（280.17s；本轮净增 15 条：round 20 是 2378） |
| **真实 MCP 传输层 e2e** | 9/9 通过，子进程退出码 0（`initialize`/`tools/list`/`tools/call`/预算/韧性） |
| 失败原因审计 | 7/7（归一化 5 项 + 跨盘符聚类 + analyze_calls 排行） |
| 参数面 + flow + code(test) 审计 | 5 段全 0 缺陷 |
| 子命令覆盖 + 契约审计 | 181 行、缺陷 0 |
| 验收 `acceptance_v02 --skip-pytest` | `hard_ok=True`、**11/11 PASS**、真实 exit 0 |

### 24.5 诚实边界

- **传输层 e2e 验的是"同一份代码在另一个进程里跑"，不是"DSH 里那个进程已经重启"。**
  它能证明"重启后会好使"，不能证明"现在已经在用新代码"。后者只有一个信号：`capability`
  里没有「⚠ 代码比进程新」（见 §23.5）。
- `reason` 字段从第 21 轮起才有；**早期 1586 条失败永远没有原因**，原因排行的样本量
  必然小于总失败量。脚本会显示差额，但历史欠账补不回来。
- 归一化是正则，必然有误伤：文件名里的长数字会变 `<N>`、路径形文本会被吃成 `<PATH>`。
  换来的是"能按类聚"。想追细节仍要读当次的 log（`reason` 只是索引，不是证据）。
- 真实账本里 `decode` 32% / `media` 39% 的高失败率**仍未被逐条归因**。这轮只建好了管道，
  下一轮才能回答"这两个家族究竟卡在哪"。

## 25. 「失败率 18.7%」其实在度量按设计的拒绝（2026-11-23 第八轮）

### 25.1 起因：去查一个我两轮前就该查的数

账本上挂着：`decode` 失败率 32.2%（1223/3800）、`media` 39.3%、总失败率 18.7%~19.9%。
我前几轮把它当"待修清单"，甚至写进报告说"下一轮才能回答卡在哪"。

这一轮真去查了。做法：`calls.jsonl` 的 `reason` 只覆盖新调用，但**每次调用还有一份完整
payload JSON**（含 `conclusion`），散在 6 个 `toolgroup_logs/` 目录里（含早先 bench 的冻结
快照）。把这些 payload 全扫一遍、用**同一套归一化**把结论聚起来，就能事后还原历史原因。

```
扫描 593 份单次 payload（跨 6 个日志目录）
失败 178 条（30.0%）

=== 失败原因排行
   25  14.0%  APK 操作需要文件路径（params.path）
    9   5.1%  文件不存在：<PATH>
    7   3.9%  没查到可靠依据（DAH 不做无证据回答）
    7   3.9%  traceback 解析失败：没有 traceback 文本
    7   3.9%  没找到符号 nope_xyz：…（探针用的假符号）
    7   3.9%  测试跑完但未通过：passed=0 failed=1 errors=0
    6   3.4%  code 需要 params.workspace（工作区路径）
    6   3.4%  deliver 需要 task（需求描述）或 params.spec_path
```

**头号原因「APK 操作需要文件路径」25 次，来自 `audit_coverage.py` 自己的探针**——
它故意不带参数调每个子命令，验证"失败时是否给了下一步"。也就是说这个"失败"是
**按设计的成功**，却被记成了失败。同理 `apk-dex-find 需要 params.query`、`code 需要
params.workspace`、`deliver 需要 task` 全是探针/缺参。

### 25.2 修法：给失败**归类**，让指标可解释

只记 `reason` 不够——`reason` 回答"具体是什么话"，`kind` 才回答"这算哪种事"。所以加一层
确定性归类（`toolgroup._classify_failure`，按文案启发式，顺序敏感）：

| kind | 含义 | 要不要修 |
|---|---|---|
| `bug` | 内部异常 / 实现 bug | **要修** |
| `missing-param` | 调用方少给必填参数（含覆盖率探针） | 用法信号 |
| `env` | 缺 sidecar / 依赖 / 端点 | 环境问题 |
| `notfound` | 文件/路径不存在 | 输入问题 |
| `evidence` | 诚实地说「查不到依据」 | **正确行为** |
| `timeout` | 超时 | 看预算 |
| `usage` | 输入格式不对 | 用法信号 |
| `empty` / `other` | 结论为空 / 没归类 | 需人工看 |

归类结果（同一批 178 条失败）：

```
missing-param    91  51.1%   少给必填参数（含覆盖率审计探针）
other            42  23.6%   未归类（需人工看）
notfound         13   7.3%   文件/路径不存在
env              10   5.6%   缺 sidecar/依赖/端点
usage            10   5.6%   输入格式不对
evidence          7   3.9%   诚实地说「查不到依据」—— **正确行为**
timeout           5   2.8%   超时

→ 像真 bug 的只有 0 条（0.0%）
```

按 action 拆开更直白：

```
decode   失败 77 → missing-param×64, other×8, notfound×5
code     失败 37 → other×20, missing-param×8, usage×7
media    失败  5 → env×2, notfound×2, other×1
```

**`decode` 的 32% 失败率里，64/77 是我自己的覆盖率探针。`media` 一次真 bug 都没有。**
那个数字从来不是"工具坏了"，而是"我在测它会不会正确拒绝"。

### 25.3 副产品：`other` 桶里挖出一个真 bug

归类后 `other` 占 23.6%，太肥。逐个看，发现三条可疑，然后**先用当前代码复验**（不照旧日志
修东西）：

| 历史现象 | 当前代码复验 | 结论 |
|---|---|---|
| `code read` → 结论「读取 None 行 None」 | 现在输出 `code(read) 失败：ValueError: escapes-root…` | 旧日志，已作废 |
| `code patch` → 结论「锚点补丁 X 失败」不说原因 | 现在输出 `code(patch) 失败：anchor-ambiguous` | 旧日志，已作废 |
| `vision` `ok=false` 但结论「视觉检查成功」 | **现在依然是坏** | **真 bug** |

真 bug 的根因比表面严重：

```python
# tool_visual 返回的是 {"summary","action","engine","result"} —— 没有顶层 ok
return {"summary": summary, "action": action, "engine": "dah.bridge.visual", "result": result}

# 而 _act_vision 读的是顶层：
ok = bool(result.get("ok"))        # 永远 None → False
```

**所以 `vision` 无论成败都报 `ok=false`**，只是结论文案（从内层读的）会说"成功"——
`ok` 与结论自相矛盾，模型会看到一个"失败"然后被告知"成功了"。

修法：从内层 `result.ok` 读状态；失败时结论必须携带真实原因（`error`/`hint`），不再套用成功文案。

**顺带修掉一个沉默替换**：没给 `image` 时，视觉模块会拿**当前屏幕**去评审，结论却像在
评审"你给的那张图"。现在明确写：

```
视觉检查成功（未给 image，评审的是当前屏幕）
```

反向也验了：**给了 image 时不许**声称评审的是当前屏幕（反向误报同样有害）。

### 25.4 测试与门禁

新增 `tests/test_vision_honesty.py`（**8 条**，全部离线：把 `bridge.visual` 打成桩）。
`data/audit_reason.py` 扩到 9 段（加归类与账本 `kind` 一致性）。

| 用例组 | 钉住什么 |
|---|---|
| ok 与结论一致 3 条 | 内层 ok=True 必须报成功（**"永远报失败"的直接回归**）；内层 ok=False 时不许宣称成功；失败结论必须带真实原因 |
| 契约 1 条 | 明确钉死「`tool_visual` 没有顶层 ok，要去 result.ok 读」 |
| 沉默替换 3 条 | 没给 image 必须点明"评审的是当前屏幕"；给了 image 不许声称屏幕；page 缺 url 也要有说法 |
| 链路 1 条 | 不论成败结论非空、失败必给下一步 |

一个性能教训：这 8 条第一版跑 **40.8s**，因为其中两条真调了本机 VLM 端点。
把 `bridge.visual` 的 `ui_review`/`capture_and_review`/`open_url` 打桩后 **0.17s**——
同样的覆盖率，**快 240 倍**。单测不该依赖本机服务在线。

本轮最终状态：

| 项目 | 结果 |
|---|---|
| 全量测试 | **2401 passed / 1 xpassed**（292.68s；本轮净增 8 条：round 21 是 2393） |
| 失败原因审计 | 9/9（归一化 6 项 + 跨盘符聚类 + analyze_calls 排行 + 归类 8 例 + 账本 kind） |
| 历史复盘 | 593 份 payload / 178 条失败 → **0 条真 bug**，`missing-param` 占 51.1% |
| 参数面 + flow + code(test) 审计 | 5 段全 0 缺陷 |
| 子命令覆盖 + 契约审计 | 181 行、缺陷 0 |
| 真实 MCP 传输层 e2e | 9/9，子进程退出码 0 |

### 25.5 诚实边界

- **`kind` 是基于文案的启发式归类，不是从调用栈判定**。它回答"这批失败里有多少像真 bug"，
  不回答"某个失败到底是不是 bug"——要后者得读当次 log。文案改了归类就会变，所以归类规则
  本身有测试钉住（8 个代表性结论）。
- **`other` 仍有 23.6%**。这轮从里面挖出 1 个真 bug，但不保证挖干净了；而且这批 payload 只有
  593 份（日志会轮转），**不是全部 7966 次调用的完整样本**。真实比例未知。
- 覆盖率审计的探针**故意**制造 `missing-param`，所以 `missing-param` 这个桶天生被污染；
  把它当"用户经常忘参数"的证据是错的——严格说只有排除审计时段才能读这个数，本轮没做这个切分。
- 我**差点修错东西**：`capture(path=不存在的目录)` 报 `ok=true` 让我以为"报告了不存在的文件"，
  实测它真的创建了目录并写成成功——诚实。如果当时直接照着猜想去改，就会把一个正确实现改坏。
  这也说明"旧日志 + 猜想"不能当 bug 证据，必须用当前代码复验。

---

## 26. 常驻提示面：§10 那 7,737 字符在每轮都收费，而它并不是「让 DSH 用上 DAH」的原因（2026-11-24 第九轮）

### 26.1 触发点：先量真实采用率，再决定改什么

第 23 轮开工先跑 `scripts/bench_dsh_usage.py`（读 DSH 会话日志，不靠模型自述）：

```
会话 52（子代理 99 已排除） · 真人提问 267 · 工具调用 21,522
会话形态：group（2 工具常驻）4 个 · legacy 0 · hidden 48 个
dah 调用 20 次 / 21,522 = 0.09%
T1 召回 · 严格：23 个机会，覆盖 1 → 4.35%
T1 召回 · 宽口径：51 个机会，覆盖 1 → 1.96%（不可见会话 0/49 = 0%）
```

第一眼像是「可见性坏了」，其实不是：`~/.dsh/profiles/desktop/cordis.patch.yml` 里
`mcp-lazy-manager.serverProfiles.dah.pinned: true` 是好的，48 个 hidden 全是 **pinning
（2026-11-21 19:00）之前的历史会话**。加 `--since 2026-11-22` 只看之后：**3/4 会话已是 group 形态**。

结论：**结构上已经调得到，剩下的是「想到了没有」**。所以这轮的杠杆点不在 visit 配置，
而在「常驻提示怎么教模型想起 DAH」——以及它为这件事付了多少钱。

### 26.2 度量：19,084 字符里 40% 在讲 DAH

新增 `data/audit_prompt_surface.py`（成本 + 召回覆盖双口径，字符精确 / token 估算）：

```
AGENTS.md 19,084 字符 ≈ 11,424 tokens（每轮注入）
  ## 1.5 工具选择          813 字符 ≈  445 t   预算  900  ok
  ## 10. DAH 工具组      7,737 字符 ≈3,876 t   预算 3200  ⚠ 超 4,537
DAH 专属常驻面：§1.5 + §10 = 9,940 字符 ≈ 4,862 tokens/请求
召回覆盖：30/31 个 action 被点名（漏 bridge）
```

`AGENTS.md` 进系统提示，**每个会话每一轮**都会重发。9,940 字符的 DAH 专属面按 100 轮会话算
就是 ~48 万 tokens 的输入侧成本（缓存命中打折也仍然线性）。而 `docs/BENCH.md` 第 603 行早就记着
一条同向证据：**§10 的长表写好后「实测 0 次自然调用」——真正让 DSH 开始调 DAH 的是 pinned 常驻。**

也就是说：那段表的边际收益很低，成本却每轮都付。

### 26.3 压缩之前先补洞：`Spec.notes` 写了但从来不显示

压缩计划要求「把长参数表搬到 `dah_help`」，但动手前查到一个更基础的问题：
`Spec.notes` 字段存在，`report`/`store`/`time`/`flow`/`data`/`sys`/`doc` **7 个家族都填了**，
而 `toolgroup.py` **从来没有读过它** —— 写了不等于会显示，等于白写。

同时发现更严重的结构性缺口：**`decode` 的 44 个子命令（APK 改包 / ELF 重定位 / arsc 改值 /
dex 引用链）根本没进注册表**。它们只活在 `DECODE_SUBS` 元组与 `~/.dsh/AGENTS.md` §10 的散文里，
所以：

- `dah_help query=apk` 结构上回不出东西（子命令还被折叠成 `apk*`）；
- 「参数名打错」的诚实提示（`kit.track`）接不上——它按声明的参数名判断，legacy 家族一个都没声明；
- 知识只能硬写进常驻提示，改一次要人肉同步两处。

这才是 §10 必须写那么长的**真实原因**。

### 26.4 三处改动（都带结构性测试，不靠自觉）

| 改动 | 文件 | 为什么不是「加个说明」 |
|---|---|---|
| legacy 子命令目录（44 条：名字/参数面/做什么） | `dah/kit/legacy.py`（新）+ `kit.SPEC_INDEX` | 名单对着 `DECODE_SUBS`、必需参数对着 `APK_REQUIRED`/`APK_EXTRA_REQUIRED`/`ELF_REQUIRED`，`tests/test_legacy_subs.py` 双向核对，只改一半就红 |
| `dah_help` 词级前缀命中 | `toolgroup._sub_prefix_hits` | `query=apk` / `apk-arsc` / `elf` / `dex` 现在给出**整组**子命令与参数面（以前只给一行 action 明细） |
| 族级「要点」渲染 | `toolgroup._family_note` / `_note_lines` | 把 §10 里的工作流知识（APK 改包四步、ELF 别硬编码 `va-0x4000`、`code test` 用 `paths`）搬到**按需查询**里，`notes` 从此真的会显示 |

实测（进程内，`data/verify_help_notes.py`，避免拿常驻旧进程当证据）：

```
[OK] query=apk      → apk-repack…（前缀命中整组）
[OK] query=apk-arsc → apk-arsc-patch…
[OK] query=dex      → apk-dex-refs…
[OK] query=elf      → elf-reloc…
[OK] query=decode   → 全表 + 要点（APK 改包四步）
[OK] 空 query 不带要点（要点是按需信息，不占目录）
```

### 26.5 压缩结果

`~/.dsh/AGENTS.md` §10：**7,737 → 2,777 字符（省 4,961）**，DAH 专属常驻面
**9,940 → 4,979 字符（≈4,862 → 2,433 tokens/请求）**，`AGENTS.md` 全文 19,084 → 14,12x。

而压缩**没有靠删信息**：

- 31 个 action 全部仍在信号表里（顺带补上漏掉的 `bridge`）；
- 15 条纪律一条不少，`ok=false` 诚实失败、三级自造工具阶梯、版本漂移警告都在；
- 被搬走的 APK/ELF/arsc/dex 细节，改由两条按需路径承接：
  `dah_help query=<词>`（60~200 tokens/次）与 `docs/DAH_DISPATCH.md`（离线全表，
  **由 `data/gen_dispatch_doc.py` 从注册表生成，不进上下文**）。

### 26.6 防回涨：省 token 不能靠自觉

| 门 | 断言 |
|---|---|
| `tests/test_prompt_budget.py` | §10 ≤ 3,200 字符；31 个 action 全被点名；关键口径（优先/自己造工具/免激活/`ok=false`/`dah_help`）都在；指向的 `docs/DAH_DISPATCH.md` 必须存在；不许再写死会漂的子命令数 |
| `tests/test_dispatch_doc.py` | 离线全表 == 生成器输出（过期就红）；全表覆盖 31 action 与全部已声明子命令；**不许把全表贴回 AGENTS.md** |
| `tests/test_legacy_subs.py` | 19 条：声明 ↔ `DECODE_SUBS` 双向完整、必需参数 ↔ 三张 REQUIRED 表一致、`apk-*/elf-*` 都标 `path` 必需、`out` 写盘子命令都标必需、help 能按组列出、空 query 不带要点 |
| `data/verify_help_matrix.py` | 91 个查询（家族名/参数名/子命令名/前缀组/怪词）走完整 `dispatch`：不崩、不超 `budget=600`、不空结果。实测最大 549 tokens |
| 验收脚本 | 新增三项（`prompt_budget` / `dispatch_doc` / `help_matrix`）进 `hard_names`：**以后谁把提示面涨回去、或让 help 崩/超预算，验收直接红** |

`scripts/acceptance_v02.py --skip-pytest` 实测 **11 → 14 项全 PASS，真实 exit 0**；全量 `pytest tests` **2431 passed / 1 xpassed**（上一轮 2401，+30 条新增守护）。

### 26.7 顺手纠正的三个口径错误

1. **「110 个子命令」是错的**：实测已声明 = 92（kit）+ 44（decode legacy）= **136**；
   `docs/TOOLGROUP.md` 记的 101 是「kit 92 + 上一轮新增 9」的老口径，从没算全 decode 的 44 个。
   现在提示里**不再写死任何子命令总数**（要读就 `capability` 或全表文档），避免第三次漂移。
2. **「T1 召回 1.96%」不能当当前健康度**：那是全历史口径，49/51 个机会落在 pinning 之前的
   不可见会话里。按 `--since` 切分后才是有意义的数。
3. **`Spec.notes` 7 个家族白写**：字段有了、内容有、渲染没有——这类「写了但不显示」比缺字段更难发现。

### 26.8 诚实边界

- token 是**估算**（CJK 按 1 字 ≈ 1 token，ASCII 按 4 字符 ≈ 1 token）；字符数精确。
  真实计费以服务端 tokenizer 为准，但**方向与量级**（省 ≈2,400/轮）可靠。
- 省下来的是**输入侧前缀成本**，不是「工具调用省的钱」。缓存命中会打折，比例未知。
- 压缩后**没有做真人对话 A/B**：`tests/test_prompt_budget.py` 只保证「31 个 action 仍被点名 +
  关键口径仍在」，**不保证模型召回率不变**。这是本轮最大的未验证项，下一轮应拿真实会话前后对比。
- `decode` 的 44 条声明是**照着代码抄的**，`args` 只标「代码里真的会先校验并拒绝」的参数为必需；
  可选参数的覆盖面可能不全（漏标是安全侧：模型少传→拿到明确提示；多标才是谎）。
- `docs/` 里其它历史文档（`TOOLGROUP.md` 的 101、`TOOLBOX.md` 的 92）还有旧口径残留，
  这轮只改了会误导召回的部分，没有全量重写文档数字。

### 26.9 关掉 §25.5 的开放项：给账本加来源标记

§25.5 留了一句话：「覆盖率审计的探针**故意**制造 `missing-param`，所以这个桶天生被污染；
严格说只有排除审计时段才能读这个数，本轮没做这个切分。」——这轮做了，而且结论比预想的更硬。

**先纠正一个假设**：`audit_coverage.py` / `audit_params.py` **并没有**污染主账本 ——
它们早就把 `DAH_DATA_DIR` 指到临时目录（`audit_coverage.py:199` 给每个 action 起独立子进程）。
所以「审计探针污染」这个说法本身是错的，真正的污染源是**本项目自己的验收/基准脚本**在进程内
反复调用内核（`dispatch(...)` 直接走默认 `DATA_DIR`）。

做法：`_append_call` 支持 `DAH_LEDGER_SOURCE`，写进 `source` 字段；**只有** stdio 服务入口
（`toolgroup.main` 里 `server.run()` 之前）把它设成 `mcp` —— 那是 DSH 真实流量的唯一路径。
没设就不写该字段，正常调用的行不变胖。

实测（8,075 行历史账本）：

```
总失败率 1637/8075 = 20.3%
来源：local 8075（失败 1637 = 20.3%）          ← 全是脚本/探针，mcp 一条都没有
  ⚠ mcp 样本 <30：真实调用量太小，别拿这一行当健康度结论
decode 3872 次 / 失败 1265 = 32.7%
```

**这条数据比它看起来更重要**：账本里 100% 的记录来自本地脚本，`decode` 的 3,872 次
（32.7% 失败）几乎全是我这些轮次反复跑 APK/ELF 夹具与验收探针留下的。
所以过去几轮引用的「失败率 18.7% / 20.3%」**度量的是我自己的测试流量，不是工具健康度**；
真相是**真实 MCP 调用直到本轮才第一次被标记**（标记代码新加，而常驻进程仍在跑旧代码 ——
这本身又是一次版本漂移的现场证据）。

配套改动：

| 位置 | 改动 |
|---|---|
| `dah/toolgroup.py` | `_append_call` 读 `DAH_LEDGER_SOURCE` 写 `source`；`main()` 在 `server.run()` 前设 `mcp` |
| `data/analyze_calls.py` | 报告加「来源切分」一行；新增 `--source` / `--only-mcp`；`mcp` 样本 <30 时明确提示别下结论 |
| `tests/test_call_ledger.py` | 3 条：设了就记 `mcp`、没设就不写、MCP 入口真的会设 |

诚实边界：`source=mcp` 只覆盖**重启之后**的调用；历史 8,075 行永远是 `local`，
无法追溯哪一条是真人在 DSH 里用的。想读真实健康度，得从下个重启点开始累积样本。

## 27. 剩下 7 个 legacy action：子命令声明从「散文」搬进注册表（2026-11-24 第十轮）

### 27.1 缺口

上一轮（§26）把 `decode` 的 44 个子命令声明进注册表时，剩下的 legacy action 还是原样：
子命令名只写在 `ACTION_DOC[action]["args"]` 的一句话里（`sub(map|read|explain|…)`），
参数名只写在 handler 的 `params.get("…")` 里。于是同样三个后果：

| 后果 | 具体表现 |
|---|---|
| help 查不到 | `dah_help query=code` 只回一行 action 级明细，13 个子命令一个都不列 |
| 打错字没人纠正 | `kit.track` 按**声明的参数名**判断，legacy 一个都没声明 → 提示静默消失 |
| 参数面展示不全 | 模型只能猜 `code test` 该用 `paths` 还是 `target` |

`code` 是账本里第二高频的 action（843 次、失败率 25.5%），这条缺口每天都在付钱。

### 27.2 办法：从实现里抽，不手写

手写 42 个子命令的参数面必错（少一个 `?` 就把可选写成必需）。新增
`data/audit_legacy_params.py`，用 AST 从 handler 里抽：

- 走 `HANDLERS[action]` 拿真实函数对象（不猜函数名），`ast.parse` 后按
  `sub == "x"` / `sub in ("x","y")` 找分支；
- `shared` = 分支**之前**读的参数（作用于全部子命令）；`reads` = 分支内读的参数；
- 名单以 handler 里的 `subs = (...)` 元组为准 —— `code run`、`context add`/`stats`、
  `spec spec` 这些走的是 `else` 默认路径，没有分支，只按分支收会漏。

两处**必须纠正的推断错误**（都是第一版踩的坑）：

1. `ast.walk(If)` 会把 `orelse`（整条 elif 链）一起吞进来 → `map` 分支「读到」了
   `read`/`explain`/`lint` 的参数。改成只 walk `node.body`。
2. 从失败文案里抓 `params.<name>` 时把**示例 JSON** 也算进去了 → `code` 全部子命令都
   「必需 workspace」。改成只读**结论行**，并发现 `code` 的真实语义是
   「workspace **或** path」，两个都不能标必需。

### 27.3 「必需」只认两种证据（多标必需是撒谎）

声明里带 `?` 才是可选，不带就是必需。标必需只认：

1. AST 证据：分支里 `if not …params.get("x")`、`v = params.get("x"); if v in (None,…)`，
   或失败文案点名（仅限**单子命令**分支，分组分支的并集会污染）；
2. 运行时证据：**只传 `sub`** 调一次，看它拒绝时结论行点名了哪些 `params.X` ——
   空参数必然在读盘/写盘前被拒，且跑在临时 `DATA_DIR` 里。
   结果落成 `data/bench/legacy_required.json`（可复算、可审计）。

最终只有 9 处标必需：`context round→facts`、`context resume→workspace`、
`context boost→query`、`bigproject state/impact/resume→workspace`、
`bigproject rename→new,old`、`learn search→query`、`spec plan→spec_path`、`code run→path`。
其余一律可选 —— 宁可漏标（代码自己仍会拒绝并说缺什么），也不谎称必需。

### 27.4 结果

| 指标 | 前 | 后 |
|---|---|---|
| 已声明子命令 | 136（92 kit + 44 decode） | **178**（92 kit + 86 legacy） |
| 参数面审计覆盖 | 声明面 92 / 发现面 11 家族 | **声明面 178 / 发现面 19 家族**，缺陷 0 |
| `dah_help query=code` | 1 行 action 明细 | **13 个子命令 + 参数面**（585 tokens，仍低于 600 预算） |
| legacy 参数打错 | 无提示（静默） | `提示：参数 pathss 未被读取，可能想用 path` |

新增 42 条声明分在 7 个目录（`code`/`context`/`bigproject`/`learn`/`spec`/`recall`/`vision`），
全部走同一个 `dah/kit/legacy.py` + `kit.SPEC_INDEX`，所以 help、参数面提示、离线全表
（`docs/DAH_DISPATCH.md`，18,594 字符）三处**同时**生效，不需要各写一份。

### 27.5 防漂移：18 条结构性测试

`tests/test_legacy_subs_drift.py`（新增 18 条，全套 2452 passed / 1 xpassed）：

| 断言 | 拦什么 |
|---|---|
| 实现里每个 `sub == "x"` 分支都必须被声明 | 少声明 = help 里查不到那条路 |
| 声明必须 ⊆ `ACTION_DOC` 里作者写的 `sub(a\|b\|c)` 名单 | 多声明 = 假能力，模型照着调会拿到「不支持 sub」 |
| 实现里 `reads` 的参数，声明里必须有 | 参数面展示不全 / 打错字提示给不出 |
| 标必需的参数必须有 AST 或运行时证据 | 谎称必需（模型以为非传不可） |
| 4 个 action 的笔误必须当场提示「可能想用 X」 | 提示链静默失效 |

### 27.6 诚实边界

- **`computer` 没有声明**：它的「sub」其实是 pc sidecar 的工具名（运行时才知道有哪些），
  静态列不出来；`vision` 的 4 个子命令是按 `ACTION_DOC` 手写的（handler 用别的变量名分派，
  AST 拿不到 `subs` 元组）。这两个属于已知缺口，不是遗漏。
- **`code` 的 `shared` 是假信号**：handler 开头把 30+ 个参数全读一遍，所以「shared」不能
  抄给每个子命令；`code` 的声明用「分支参数 + path/paths/workspace/limit」这 4 个通用项。
- **可选参数可能仍不全**：AST 只能看到 `params.get("…")` 字面量；通过 `**params` 透传给
  子模块的读法看不见。这类漏标是安全侧（模型少传 → 代码给明确提示）。
- 本轮**没有**做真实 DSH 会话的效果对比：`dah_help query=code` 从 1 行变 13 行是确定性改动，
  但「模型因此少走几轮」只能靠重启后的真实样本验证（`source=mcp` 从上一轮才开始记账）。

## 28. 把「挑毛病」换成不变量：2,561 次畸形调用的模糊审计（2026-11-24 第十一轮）

### 28.1 动机：手工挑毛病不可持续

前十几轮的缺陷都是**手工撞上**的：缺参数、静默截断、参数名打错、`None` 显示成字符串、
flow 变量接不上……每一条都值得修，但发现方式不可复制 —— 进度取决于我想到哪儿。

而真实调用方（模型）出错的方式是**系统性**的：给错类型、给空、给 null、路径写成数字、
`lines` 写成字符串、超长字符串、emoji。所以这轮把同类缺陷写成不变量，用畸形 payload 批量打：

1. **不许抛异常** —— 异常逃到协议层就是整个 MCP 请求失败；
2. **失败必带「下一步」** —— 诚实失败的最低要求（模型靠这行知道该补什么）；
3. **审计不许空转** —— 样本里必须真的出现失败（见 28.3）。

### 28.2 结果：2,561 次调用，0 缺陷

`data/fuzz_dispatch.py`：31 个 action、每个 action 的子命令、13 种畸形形态（空 / null-sub /
null-path / int-path / list-path / dict-path / int-lines / neg-limit / str-limit / 空串 /
emoji / 5,000 字符 / bool-where-str），跑在临时 `DATA_DIR` + 临时 cwd 里：

```
action 31 个（跳过 8 个依赖外部环境的），payload 形态 13 种，共 2561 次调用
其中诚实失败 2091 次 / 成功 470 次
缺陷 0 条：没有异常逃逸，失败都带「下一步」
```

**2,091 次诚实失败、0 条缺「下一步」**是这批代码第一次被系统性坏输入压过：
说明失败路径的参数校验、提示、下一步全是齐的，不是靠我事后补。

### 28.3 第一版审计是空转的（这条比结果更值得记）

第一版按 `is_error` 判失败，跑出来「2,561 次全部成功、0 缺陷」——漂亮的假绿。
原因是本项目的**有意设计**：`isError` 恒 `false`，内部异常一律降级成 `fail` 文本，
不抛到协议层（`docs/TOOLGROUP.md` 返回形状一节写明），这样客户端不会把「缺参数」当成
工具崩溃而中断会话。所以失败只能从正文头部 `fail` 标记看出来。

两处修正：

- `_is_failure()` 改看正文首行（而不是 `is_error`）；
- 加**前置断言**：失败数必须 ≥20，否则报「本次审计无效」。这条断言现在进了测试
  （`test_fuzz_is_not_vacuous`），防止以后有人再把判定字段改错、还以为自己在验证什么。

顺带把「`isError` 恒 false」这件事也钉成测试（`test_error_flag_is_intentionally_always_false`）：
谁要「顺手修」成 `isError=true`，会让客户端把缺参数当崩溃，必须先改文档再改代码。

### 28.4 「错类型但成功」212 条：抽查后判定为良性

470 次成功里有 212 条是「明显错类型的参数却回了 ok」。这类是**静默错误唯一可能藏身的地方**，
所以逐条列出待人工确认，抽查了 `recall`/`design`/`file`/`store`/`data`：

| 现象 | 判定 |
|---|---|
| `recall {"limit": -5}` → 「教训 0 条（query=全部）」 | 良性：`recall` 不需要 `limit`，未知参数被忽略（另有「未被读取」提示机制） |
| `file {"sub": "list", "lines": "abc"}` → 正常列目录 | 良性：`list` 不用 `lines` |
| `store {"sub": "list", "path": 12345}` → 「default 下没有键」 | 良性：`path` 不是 `list` 的参数 |
| `design {"query": true}` → 返回设计系统 | 轻度：bool 被强转成 "True" 参与打分，不产生错误结论 |

结论：**没有发现静默数据损坏**。212 条的本质是「未知参数被忽略」这个已知设计
（配合 `kit.track` 的「未被读取，可能想用 X」提示），不是缺陷 —— 但把它们列出来是必要的，
否则「470 次成功」就是一句没查过的话。

### 28.5 顺带收尾：`computer` 的最后一处声明缺口

上一轮之后只有 `computer` 没有子命令声明：它的「sub」其实是 pc sidecar 的工具名，
而且 pc 参数放在**嵌套**的 `params.params{}` 里（`{"action":"window_focus","params":{"title":"记事本"}}`）。
把它声明成同级 `args` 会撒谎，所以改成给 `computer` 写一条 `notes`：

> action 取 pc 工具名：screen_info/window_list/window_focus/screen_screenshot/vision_inspect/
> keyboard_type/keyboard_key/mouse_click/mouse_move/pc_status；pc 参数放 params.params{} 里
> （如 `{"title":"记事本"}`、`{"x":100,"y":200}`），键盘动作前必须先 window_focus 且 verified=true

至此 **31 个 action 全部可查**：30 个有子命令声明（178 条），`computer` 有显式 notes 说明
参数形态与可用动作名。`dah_help query=computer` 现在能直接看到这句。

### 28.6 门禁

| 位置 | 内容 |
|---|---|
| `data/fuzz_dispatch.py` | 2,561 次畸形调用；`--quick` 591 次；`--action X` 只打一个；`--json` 机读 |
| `tests/test_fuzz_dispatch.py` | 4 条：不抛异常 / 失败必带下一步 / **不许空转** / `isError` 恒 false 是有意设计 |
| `scripts/acceptance_v02.py` | 新增第 15 项 `fuzz_dispatch`（`--quick`，约 2s），进 `hard_names` |

`--skip-pytest` 验收：**14 → 15 项全 PASS，真实 exit 0**。

### 28.7 诚实边界

- 跳过 8 个依赖外部环境的 action（`research`/`deliver`/`verify`/`computer`/`vision`/`bridge`/
  `capability`/`help`）：它们的失败取决于网络/桌面/sidecar，不是输入处理，压也没意义。
- **不是覆盖率证明**：13 种形态是「常见的坏输入」，不是穷举；`**params` 透传、并发写、
  超时、磁盘满、权限拒绝这些路径都没压。
- 212 条「错类型但成功」只抽查了 5 个 action，其余靠「未知参数被忽略」这一统一机制解释；
  没有逐条读结果。
- 「0 异常逃逸」只覆盖 `dispatch` 这一层；MCP 传输层（stdio 分帧）另有 `e2e_mcp_stdio.py` 守。

## 29. 形状已经验过了，答案呢：28 条差分用例 + flow 变量路径缺陷（2026-11-24 第十二轮）

### 29.1 上一轮审计的盲区

`data/fuzz_dispatch.py` 只验**形状**：不抛异常、失败带「下一步」。它能证明「不会崩」，
但打不出**「答案错了」** —— 一个把 `0.1+0.2` 算成 `0.30000000000000004` 的实现，
或者把 60 天算成 59 天的实现，完全可以通过形状审计。这类缺陷对用户最致命：
**看起来成功、数字是错的**，而且永远不会自己暴露。

所以这轮做**差分**：同一个问题，DAH 算一遍，`decimal`/`zoneinfo`/`re`/`difflib`/`hashlib`/
`csv`/`json`/`zlib` 各独立算一遍，两个答案不等就是缺陷。

### 29.2 28 条用例覆盖 7 个 action

`data/audit_correctness.py`（跑在临时 `DATA_DIR` + 临时 cwd）：

| 面 | 用例 | 对照物 |
|---|---|---|
| calc | `0.1+0.2=0.3`、`2+3*4=14`、`12%*300=36`、`sqrt(16)=4`、`1/8=0.125`、`0-5=-5`、`1/0` 必须诚实失败 | `Decimal` |
| time | UTC↔上海 +8h、1/1→3/1 是 60 天、`2024-01-31 +1 月 = 2024-02-29`（月末夹取）、cron `*/15` 下一跳 | `zoneinfo`/`datetime` |
| text | 行数/字符数、正则命中数、`re.sub` 结果、url 编码、diff 是否指向那一行 | `re`/`len`/`difflib` |
| data | JSONPath 取值、坏 JSON 必须报错、CSV `where` 过滤行数 | `json`/`csv` |
| file | sha256、文件大小、中文+emoji+CRLF 读回不丢 | `hashlib`/`os.stat` |
| media | 自造 PNG 的尺寸必须报对 | 手拼 IHDR + `zlib` |
| store | 存进去的值原样读回 | — |
| **组合** | flow 变量真的传进第二步、`file replace` dry-run **不写盘**、`code patch` 真落盘 | 读文件/读结果 |

**首轮就全绿（24 条），但这不足以说明审计有效**——所以加了 4 条自证：

1. **变异测试**：把 calc 的期望值故意改成 `0.4`，审计必须报缺陷（否则断言太松）；
2. `value_of()` 只读 `· value=` 这一行，不在整段文字里找数字
   （第一版用 `Decimal(x) in numbers(text)`，日志路径里的数字就能让它假通过）；
3. 用例数 ≥20 的下限断言；
4. 该失败的必须失败且带「下一步」。

### 29.3 差分审计立刻抓到一个真缺陷：flow 的变量路径

写「组合正确性」用例时，我最自然的写法是 `${s1.out.data.value}`（以为导出包了一层 `out`），
结果 flow 报：

```
⚠ 第 2 步的 ${s1.out.data.value} 取不到该字段（变量导出了但没有这个路径）→ 已按字面量使用，结果不可信
```

**警告是对的**（这正是第 22 轮做的「静默失败变显式」），但实现里是 `scope[out名] = payload`，
正确写法是 `${s1.data.value}`。也就是说：**模型几乎一定会踩这一脚**，而当时的提示只说
「取不到该字段」，不说正确路径 —— 模型只能再猜一次（多一次往返 + 多一次失败）。

修法（`dah/kit/flowops.py::_available_keys`）：路径取不到时，把那个导出**真实的一级键**列出来：

```
⚠ 第 2 步的 ${s1.out.data.value} 取不到该字段 → 已按字面量使用，结果不可信
⚠ 正确写法：s1 的可用键：ok、conclusion、key、evidence、next、data
```

于是模型当场就知道该写 `${s1.data.value}`。顺带覆盖了列表/标量导出的两种情况
（`s1 是列表（3 项），取元素用 s1[0]` / `s1 是 str，不能再往下取字段`）。

这就是差分审计的价值：它不是「再跑一遍已经验过的东西」，而是**用真实用法去问**，
于是把「文档/直觉与实现对不上」这类缺陷翻了出来。

### 29.4 顺带确认的两处「不是 bug」

- `flow` 默认子命令是 **`plan`**（只预演不执行），要真跑必须显式 `sub=run`。
  我第一版用例忘了写，得到「将顺序执行 2 步」——这是**正确行为**，不是缺陷；
- `plan` 报「变量都能接上」而 `run` 报路径取不到：`plan` 只做**静态**变量名预检，
  深路径要跑起来才知道（代码注释里写明了），所以两者不矛盾，但**它确实是 plan 的一个盲区**，
  已记在诚实边界里。

### 29.5 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_correctness.py` | 28 条差分用例；`--case <子串>` 只跑一组；`--json` |
| `tests/test_audit_correctness.py` | 4 条：全部一致 / 变异必被抓 / `value_of` 有约束力 / 失败用例诚实 |
| `tests/test_flow_warnings.py` | +2 条：错误路径必须给可用键；正确路径必须无警告且结果对 |
| `scripts/acceptance_v02.py` | 第 16 项 `correctness`，进 `hard_names` |

`--skip-pytest` 验收：**15 → 16 项全 PASS，真实 exit 0**。

### 29.6 诚实边界

- 28 条是**抽样**，不是穷举：`time cron` 的复杂表达式、`data convert` 的多格式互转、
  `text table` 的表格边界、`media palette` 的量化、`doc`/`pdf` 的解析都没对账。
- 断言以「期望片段出现」为主（`value_of` 除外），因为 DAH 的输出是给人看的整块文本；
  严格到逐字段比对需要改协议形状，不值得。
- 差分只覆盖**确定性**子命令。`research`/`design`/`reason`/`deliver` 这类"没有唯一正确答案"
  的 action 本质上无法差分，只能靠抽样人工看。
- `flow` 那条缺陷**不是新引入**的：实现一直如此，只是没人用真实路径问过它。
  这也说明「文档直觉 vs 实现」这类分歧，只有拿真实用法去跑才会暴露。

## 30. 差分面扩到 40 条：又抓到「转换了但看不见转换结果」（2026-11-24 第十三轮）

### 30.1 扩了什么

第 26 轮 28 条差分用例只覆盖「值算得对不对」。这轮补的是**格式与边界**，
全部用 stdlib 独立算一遍对账，用例 **28 → 40**：

| 新增用例 | 对照物 | 拦什么 |
|---|---|---|
| `0 9 * * 1-5` 在周五 10:00 后 → 下周一 09:00 | `datetime`（手工算下一个工作日） | 工作日 cron 跳到周末 |
| 非法 cron `61 * * * *` 必须失败 | — | 坏表达式冒充成功 |
| `2024-01-01→01-05` 按天 = 5 段 | `date` 差值 +1 | range 端点/段数错 |
| json→csv 的列与值 | 手算 rows | 互转丢列 |
| toml→json 与 `tomllib` 一致 | `tomllib` | TOML 解析错 |
| markdown→csv 表头/数据行 | 手算 | 表格转换错 |
| 去重后的行集合 | `dict.fromkeys` | 去重逻辑错 |
| 抽 URL 的个数/内容 | `re` | 抽取漏项 |
| base64 编码 | `base64` | 编码错 |
| `data query group` 分组数 + 组内合计 | 手算 | 聚合错 |
| `file glob *.py` 的集合 | `pathlib.glob` | glob 语义错 |
| `file search` 命中数 | 手工数 | 搜索漏/多 |

### 30.2 抓到的真缺陷：`text table` 转换了，但转换结果看不见

差分用例 `markdown→csv 表头/数据行` 第一次跑就红：

```
结论：markdown → csv：3 列 × 2 行
关键：
· a   | b   | c
· ----+-----+----
· 1   | 2   | 3
· 4   | 5   | 6
```

**结论说转成了 csv，正文却是一个固定宽度对齐网格。** 查 payload 才发现
`data.text` 是对的（`a,b,c\n1,2,3\n4,5,6`），坏在**呈现层**：`key=R.table(...)`
把原表渲染成网格，转换结果只躺在 `data.text` 里 —— 而模型只能看到正文那一块。

后果有三个，都真实：

1. **模型拿不到 CSV**：想接着 `file.write` 落盘，只能自己重排一遍（或者放弃）；
2. **`to=csv` 与 `to=tsv` 输出长得一模一样**：分隔符（逗号 vs 制表符）在网格里看不见，
   模型无法确认自己拿到的是哪一种；
3. **结论与正文自相矛盾**：「markdown → csv」配一份 markdown 样式的网格。

修法（`dah/kit/textops.py::_table`）：正文直接给**转换后的文本**（`R.block(converted)`），
再补一行分隔符说明：

```
结论：markdown → csv：3 列 × 2 行
关键：
· a,b,c
· 1,2,3
· 4,5,6
· 分隔符：逗号（共 17 字符）
```

tsv 则是 `分隔符：制表符 \t`。这样「结论/正文/可复制内容」三者一致。

### 30.3 两个缺陷的共同点（这轮的方法论收获）

第 26 轮的 flow 变量路径、这轮的 table 呈现，都是**同一类**：

> 内部**数据是对的**，但**模型能看到的那一层**没把它显示出来。

这类缺陷有三个特征：单元测试全绿（`data.text` 确实正确）、代码评审看不出问题
（渲染和计算分属两个函数）、**只有拿真实用法去问才暴露**。差分审计恰好就是
「真实用法」的机器化版本 —— 它不看 `data`，只看模型能看到的那块正文。

所以这两轮的结论不是「又修了两个 bug」，而是：
**审计要对着「模型实际看到的东西」写断言，而不是对着内部数据结构。**
第 26 轮的 `value_of()` 与这轮的「Key 行里必须出现 `a,b`」都是这条口径。

### 30.4 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_correctness.py` | 28 → **40** 条差分用例（新增 cron/range/convert/table/lines/extract/base64/query/glob/search） |
| `tests/test_kit_text.py` | +2 条：转换结果必须出现在 Key 行；csv 与 tsv 必须可区分 |
| `scripts/acceptance_v02.py` | 第 16 项 `correctness` 覆盖全部 40 条 |

### 30.5 诚实边界

- 仍然只覆盖**确定性**子命令；`reason`/`design`/`research` 这类没有唯一解的 action 无法差分。
- `time cron` 只验了 `0 9 * * 1-5` 与 `*/15` 两种形态：`L`/`W`/`#` 这类扩展语法、
  多字段组合、跨月跨年边界都没对账。
- `data convert` 只对账了 json→csv 与 toml→json；yaml 内置子集（无锚点/多文档）与
  csv→yaml 未验。
- 断言仍是「期望片段出现」为主；像 `text stats` 那种多计数字段，用「数字集合必须包含
  期望值」来判，理论上可能被别的同值字段蒙过（概率低，且 `value_of` 那条已改严格）。

## 31. 文档也会骗模型：技能文件教错了 flow 变量写法（2026-11-24 第十四轮）

### 31.1 差分面 40 → 47 条

| 新增用例 | 对照物 | 拦什么 |
|---|---|---|
| `0 0 * * *` 在 12-31 23:59 → 次年 01-01 00:00 | `datetime` | 跨年边界 |
| `0 0 1 * *` 在 01-15 → 02-01 | `datetime` | 跨月边界 |
| `0 0 29 2 *` 在 2024-01-01 → 2024-02-29 | `datetime` | 闰年（实测通过） |
| csv→yaml 的键与值 | 手算 | 互转丢字段 |
| yaml 文本解析 vs `PyYAML 6.0.3` | `yaml.safe_load` | 内置子集解析错 |
| `text wrap upper` vs `str.upper` | Python | 大小写转换错 |
| `text template` 变量填充 | Python | 模板占位符错 |

**47 / 47 一致，跳过 0**。顺带补了一次防假绿的修正：用例「跳过」以前写 `return None`
（会被算成「一致」），现在必须 `return SKIP`，审计单列一行「跳过 N」；测试里还断言
**本机依赖齐备时跳过必须为 0**（有 PyYAML/tomllib 却跳过 = 有人又在偷偷 `return None`）。

### 31.2 主戏：技能文件在教错的写法

第 26 轮我自己踩过 `${s1.out.data.value}`（实现是 `scope[out名] = payload`，多一层 `.out` 就取不到）。
当时修的是**运行时报错信息**（列出可用键）。这轮顺着查「有没有文档在教这个错写法」，找到了：

`~/.dsh/skills/dah-tool-group/SKILL.md:41`

```
| 多步固定流水线 | `flow` | `steps` ≤12；`${上一步.out.data.字段}` 传值；一次调用省 N 次往返 |
```

而同一个文件第 85 行的示例是对的（`${w.data.path}`）—— **同一个技能里自相矛盾**，
且错的那条在**汇总表**里（模型最先读到的位置）。

危害比运行时警告大得多：警告至少让模型知道「这条不对」；而文档会让它**在第一次就写错**，
白跑一次调用（flow 会把字面量当表达式算，然后失败）。

同一行还写着「2 个工具 / 31 个 action / **110 个子命令**」—— 已于第 24 轮变成 178，
description 又是进**技能目录**（常驻）的文本，等于每轮都在提示一个错数字。

修法（`data/fix_skill_md.py`，幂等 + 自动备份）：

- `${上一步.out.data.字段}` → `${out名.data.字段}`（**没有** `.out` 这一层，写错会取不到字段）
  + 补一句「默认子命令是 plan，要真跑加 `sub:run`」（第 26 轮踩过的第二个坑）；
- 「110 个子命令」→「178 个已声明子命令」。

改完技能目录**实时刷新**（下一条系统提示里的 description 立刻变成 178），
说明这条链路是活的，不依赖重启。

### 31.3 同时补强 `flow` 的要点（notes）

`dah_help query=flow` 的要点原来只说「steps ≤12；禁止递归 flow；每步 budget 均分」，
没讲变量路径规则。现在补成：

> steps ≤12；禁止递归 flow；每步 budget 均分。变量写法 `${out名.字段}`——导出的是整块 payload，
> 所以写 `${i.data.value}` 或 `${i.conclusion}`，没有 `.out` 这一层（写成 `${i.out.data.value}`
> 会取不到字段、按字面量算，虽会警告但白跑一次）；默认子命令是 plan（只预演），要真跑必须显式 sub=run

这一行把第 26 轮踩的**两个**坑都写进了模型会读到的地方（help 要点），
比只写在测试里更有用。

### 31.4 三个缺陷的共同规律（累计第 4 次）

| 轮次 | 缺陷 | 类别 |
|---|---|---|
| 26 | `${x.out.data}` 取不到字段，提示不说正确路径 | **运行时提示不够** |
| 27 | `text table` 转换结果不在可见正文里 | **呈现层丢信息** |
| 28 | 技能文件教错 `${x.out.data}`；子命令数过期 | **文档骗模型** |

四次的共同点都是：**代码是对的，模型拿到的那一层是错的/缺的**。
所以审计的对象应该是「模型实际看到的一切」：正文（26/27）+ 文档与技能（28）。

### 31.5 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_correctness.py` | 40 → **47** 条；新增 `SKIP` 语义（跳过单独统计，不再混进「一致」） |
| `tests/test_audit_correctness.py` | +2 条：不许静默跳过；`SKIP` 不能被当成通过 |
| `data/fix_skill_md.py` | 技能文件两处修正（幂等 + 备份） |

`--skip-pytest` 验收 16/16 PASS；全量 `pytest tests` **2470 passed / 1 xpassed**。

### 31.6 诚实边界

- 技能文件修正**没有自动校验**：`tests/test_dsh_adoption.py` 只检查 description 里有没有
  几个信号词，不检查「`${…out.data…}` 这种错写法不许出现」。要守它得加一条正则断言，
  这轮没加（下一轮补）。
- cron 仍只覆盖 5 种表达式形态；`L`/`W`/`#` 扩展语法、秒级 cron 都没验。
- `data convert` 覆盖 json→csv / csv→yaml / toml→json；yaml→json、csv→sheet 之类未验。

## 32. 可见性审计：把「模型看不到」变成机器可查（2026-11-24 第十五轮）

### 32.1 起因：连续三轮、同一类缺陷

| 轮次 | 缺陷 | 类别 |
|---|---|---|
| 26 | `flow` 变量路径取不到，旧提示不说正确路径 | 运行时提示不够 |
| 27 | `text table` 转换结果只在 `data.text`，正文是网格 | 呈现层丢信息 |
| 28 | 技能文件教错 `${x.out.data}`、子命令数过期 | 文档骗模型 |

三次的共同点：**代码是对的，模型拿到的那一层是错的或缺的**。
前两次都是我自己撞上的，这次把那个口径做成机器可查的东西。

### 32.2 做法：payload vs 正文的覆盖度

`data/audit_visibility.py`：

1. 45 个**真实成功调用**的语料（每个可本地跑的 action 一条，写类落在临时目录）；
2. 从结果的 `log.data` 里递归收集长度 ≥12 的字符串（跳过 `path`/`out` 这类"位置"字段）；
3. 用「最长公共子串 ÷ 字符串长度」算**可见覆盖率**，< 60% 就记为疑似不可见；
4. 正文里出现 `截断`/`另有`/`省略` 等显式省略标记时不算（诚实省略可以接受）。

结果：**45 个调用，疑似 0 处**（允许清单见 32.4）。

### 32.3 探测器自己也要被验（两次误报修正）

第一版报 7 处，全是假阳性 —— 而且是被**自检**抓出来的：

| 误报 | 原因 | 修正 |
|---|---|---|
| `time.local`/`utc`/`next[]`（覆盖 31%） | `data` 存 ISO（`2026-11-24T01:33:45.341644+08:00`），正文写 `2026-11-24 01:33:45+0800` —— 同一时刻两种写法 | 加「数字序列足够长且一致即算可见」 |
| `code.text`（覆盖 59%） | 正文每行带行号前缀（`1| def main():`），把连续源码串切断 | `compact()` 去掉行号前缀 |
| 多行内容普遍偏低 | 正文用「· 」分条，`\n` 变分隔符把连续覆盖腰斩（实测 29%） | `compact()` 去掉空白与 `·`/`\|`/`─` 等装饰后再比 |

所以 `--selftest` 里固定三条断言：**旧 table 缺陷必须被抓**、**正常显示不许误报**、
**同值不同写法不许误报**。没有这一步，「疑似 0 处」可能只是探测器坏了
（第 25 轮模糊审计就栽在「2,561 次全成功」的假绿上）。

### 32.4 允许清单：把「已确认良性」固定成基线

| 字段 | 为什么不显示也合理 |
|---|---|
| `time.start` / `time.end` | `time diff` 的答案是天数，起止时刻只是内部值 |
| `text.unified` | 正文给的是渲染后的逐行 diff（含 `-`/`+` 行），原始 unified 串不必重复 |
| `file.left` / `file.right` | `file compare` 正文**直接给 unified diff**，原始文件内容不该塞进来 |
| `code.notes` | 提示项备注，正文已给关键结论 |
| `flow.steps` | 每步的 `next` 只保留末步（预算优先给结果） |

清单有测试守着：键必须写成 `action.字段`、理由必须 ≥8 字（防止写「同上」糊过去）。
这样以后跑审计只会报**新增**的疑似项，不会每次都刷同样几条。

### 32.5 顺带确认：`file compare` 本身是好的

审计报 `file.left/right` 不可见，去查才发现 `file compare` 正文里**已经直接给了
unified diff**（`-line2` / `+CHANGED`），只是把原始文件内容留在 `data` 里 ——
这正是「不该塞进正文」的正确取舍。**误报有时也是有用的**：它逼我把这条实现读了一遍。

### 32.6 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_visibility.py` | 45 个真实调用 + 覆盖率判据 + 允许清单 + `--selftest`（3 条）+ `--summary` |
| `tests/test_audit_visibility.py` | 4 条：自检通过 / 真语料 0 疑似 / 覆盖大部分 action / 允许清单有理由且带前缀 |
| `scripts/acceptance_v02.py` | 第 17 项 `visibility`（含自检），进 `hard_names` |

`--skip-pytest` 验收：**16 → 17 项全 PASS，真实 exit 0**。

### 32.7 诚实边界

- **只覆盖 45 个调用**（每个可本地跑的 action 一条）：同一 action 的不同子命令、
  不同参数形态都可能呈现方式不同，这里只抽样。
- 覆盖率是**字符级**判据：语义上「摘要 vs 原文」它分不清，所以才有允许清单，
  而允许清单是**人判的**，可能漏判（把该报的放行了）。
- 跳过的 action：`net`/`research`（要网络）、`computer`/`vision`（要桌面）、
  `deliver`/`verify`/`bigproject`（要真项目且慢）、以及元信息类（`help`/`capability` 等）。
- 探测器只验「内容有没有出现在正文」，**不验呈现顺序、不验可读性**。

## 33. 第 23~29 轮从没进过 MCP 进程：检测器被自己的漂移吃掉（2026-11-24 第十六轮）

### 33.1 起因：比"某处 bug"更严重的事实

查进程（`Get-Process python | StartTime`）：`python -m dah.toolgroup` 的两个进程
（pid 24504 / 24552）起于 **2026-11-23 19:24:06**；而 `dah/` 下源码最新改动是
**2026-11-24 01:18:01**（`dah/kit/flowops.py`）。同一句话问两遍，答案不一样：

| 探针 | 活的 MCP 进程返回 | 新代码（进程内直接调）返回 |
|---|---|---|
| `dah_help query=apk` | **1 行**（`decode` 的 action 级说明） | **17 行**子命令明细，命中 21/44 个 apk 子命令 + `要点（decode）：…` |
| `capability` | **没有**「代码状态」这一行 | 第一条：`代码状态：进程与磁盘一致 fp=960b597dab80（115 个源文件）` |

结论：第 23~29 轮的改动（legacy 44 个子命令进注册表、help 前缀命中、族级要点、
flow 变量路径修正、`text table` 呈现修正、可见性审计…）**对模型全部不可见**，
而工具一直返回 `ok`。这不是"某个子命令写错了"，是**七轮的验证都建立在旧代码上**。

### 33.2 为什么第 20 轮的检测器没报

两个假阴性，都致命：

| # | 缺陷 | 机制 |
|---|---|---|
| 1 | **基线晚记** | `freshness` 是懒加载的（`_act_capability` 里才 `from . import freshness`），基线 = "第一次调用那一刻磁盘上最新的 mtime"。若首次调用发生在改完代码**之后**，`stale` 永远为 false |
| 2 | **检测器被自己的漂移吃掉** | 报告漂移的代码就在 `toolgroup.py` 里。漂移的正是它时，那段代码在进程里**根本不存在**，于是连一个字都不会提示（本节的实测就是这种情形） |

### 33.3 修法：基线钉在进程启动，判据搬到进程外面

三层，缺一层都不够：

1. **`dah/__init__.py`**：`STARTED_AT = time.time()`，并**主动** `from . import freshness`
   （不再懒加载）→ 基线 == 包导入时刻 ≈ 进程启动，堵住假阴性 1。
2. **源码指纹 `fp`**：`sha1(排序后的 相对路径+字节数+mtime)` 前 12 位。
   `stale` 不再只看 mtime，**指纹不一致也算漂移**（文件被换掉但 mtime 没变也抓得到）。
3. **账本留证 + 提示置顶**：每次调用都记 `fp` + `pid`；`capability` 把代码状态放
   **第一条关键信息**（原来追加在末尾，budget 一紧就被裁掉）。

外部判据 `data/audit_live_version.py` 才是堵住假阴性 2 的那层：算磁盘 fp，
读账本里每个 pid 最后报告的 fp，一比就有结论 —— **不依赖被测进程的代码是否还活着**。

| 账本里那行的 `fp` | 判定 |
|---|---|
| 等于磁盘 fp | 一致 |
| 不等于磁盘 fp | 漂移（明确证据） |
| 压根没有 `fp` | 代码早于指纹机制 → **必然**漂移，且它连提醒都不会给 |

### 33.4 实测：机制端到端成立

```
版本漂移审计：磁盘 fp=960b597dab80，窗口内 3 个进程，发现 1 个进程在跑**旧代码**
· 旧格式行（无 pid）：漂移（无 fp → 代码早于指纹机制，必然 stale）（4655 行，最后 2026-11-24T01:44:40）
· pid:29372：一致（2 行，最后 2026-11-24T01:47:19，最近 action：calc/help）
· pid:27032：一致（1 行，最后 2026-11-24T01:46:53，最近 action：capability）
下一步：重启 DSH（关闭再打开，常驻 MCP 进程才会重新加载源码），之后随便调一次 mcp__dah__dah，再跑本审计确认变成「一致」
exit=1
```

新起的进程立刻被判「一致」，活的 MCP 进程被判漂移 —— 证明判据不是在自说自话。
判据自检 5/5：同指纹判一致 / 异指纹判漂移 / 无 fp 判漂移 / 窗口过滤生效 / 脚本行默认排除。

### 33.5 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_live_version.py` | 外部判据 + 5 条自检 + `--window`/`--all`/`--json`；一致退 0、漂移退 1、无证据退 2 |
| `tests/test_live_version.py` | 12 条：基线==进程启动 / 包导入即初始化 / 启动前不算漂移 / 启动后必须报 / 指纹单独也算漂移 / 指纹稳定 / 指纹对改动敏感 / 账本带 `fp`+`pid` / `capability` 首条是代码状态 / 自检全绿 / 空窗口不冒充一致 / 旧格式行被点名 |
| `scripts/acceptance_v02.py` | 最后一项 `live_version`（**只跑自检**，不判活的 MCP 状态——那取决于用户有没有重启 DSH，不该让验收因此变红），进 `hard_names`（进度标签改成动态编号：分母随 `--skip-pytest`/`--full` 变化，原来自相矛盾的 `/11`、`/13`、`/18` 已清掉） |

### 33.6 为什么这条要单独写一节

「改了没生效」是所有自查手段里唯一**会反噬**的缺陷：它让之后每一轮的验证都建立在旧代码上，
而工具照样返回 `ok=true`。它有两个性质值得记住：

- **不能只靠进程内自查**：漂移正好命中报告者时，报告者不存在。必须有一个外部判据，
  而外部判据不能信"进程说自己是谁"——要让进程把"我是哪一版"写进一个**不经过它的代码**
  就能读的地方（账本行），外部一比对就有结论。
- **提示的位置也是正确性的一部分**：`capability` 的代码状态原来在末尾，被预算裁剪掉就等于没有。
  凡"必须被看到"的行，都得排在最前面。

### 33.7 诚实边界

- 指纹是「相对路径+字节数+mtime」不是内容哈希：改内容但字节数相同、mtime 又没变时不会变
  （正常编辑碰不到，但理论上存在）。
- 只覆盖**被调用过**的进程：起好了没人调的进程不会出现在账本里。所以"一致"证明的是
  "有调用记录的那些进程与磁盘一致"，不是"本机所有 DAH 进程都一致"。
- 无 `pid` 的旧格式行只能整桶判漂移（4,655 行里混着本地审计脚本与 MCP 调用，无法回溯区分）。
- **本轮没有重启 DSH**：常驻进程仍在旧代码上，所以第 23~29 轮的改进此刻仍未被模型见过。
  重启后需要再跑一次审计，直到 33.4 的结论变成「一致」。
- 顺带发现本机有**两个** `python -m dah.toolgroup` 进程（pid 24504 来自 `<slm2-root>\.venv`、
  pid 24552 来自 `<python-dir>`），都是 19:24 起的旧版本；为什么会拉起两份没查清。

## 34. cron 扩展语法：注释承诺了代码做不到的事（2026-11-24 第十七轮）

### 34.1 起因：自己写下的开放项

第 31 节（上一批差分用例）的诚实边界里写着：

> `time cron` 只验了 `0 9 * * 1-5` 与 `*/15` 两种形态：`L`/`W`/`#` 这类扩展语法、秒级 cron 都没验。

排期（"每月最后一个工作日"、"第三个周五"）是 Agent 的高频需求，而 `L`/`W`/`#` 恰好是表达它们的
唯一写法。所以这轮既补功能，也给功能配上不像自证的判据。

### 34.2 补了什么

| 写法 | 含义 | 例子 |
|---|---|---|
| `L`（日字段） | 当月最后一天 | `0 9 L * *` |
| `LW`（日字段） | 当月最后一个工作日 | `0 9 LW * *` |
| `nW`（日字段） | 离 n 号最近的工作日 | `0 9 15W * *` |
| `nL`（周字段） | 当月最后一个周 n | `0 9 * * 5L` |
| `n#k`（周字段） | 当月第 k 个周 n | `0 9 * * 3#2` |
| `?` | 这一边不限定（等同 `*`） | `0 9 ? * 1` |

同时把日/周的组合语义改成标准 cron（Vixie/ISC）：**两边都受限时取 OR**（满足其一即触发），
只要有一边是 `*`/`?` 就只看另一边。

### 34.3 顺带挖出三个真问题

| # | 问题 | 机制 |
|---|---|---|
| 1 | **`7=周日` 是死代码** | 归一化 `7→0` 写在范围校验**之后**，而 `7 > 6` 早被 `超出范围` 拒掉。注释一直承诺一个做不到的写法 |
| 2 | 日+周语义是 AND | 与标准 cron 不符：`0 0 13 * 5` 在标准 cron 里是"13 号**或**周五"，原来是两者都要满足，等于悄悄改写了用户意图 |
| 3 | `1W` 的月初夹取 | 1 号撞上周六时必须往**后**走到 3 号（周一），不能跨到上月 31 号；月末同理往前。这是最容易写错、且错得"很像对的"的一支 |

第 1 条是这轮最有价值的发现：**注释/文档承诺了一个代码根本没走到分支的行为**。
它和第 28 节「技能文件教错 flow 变量写法」是同一类病，只是载体从文档换成了代码注释。

### 34.4 判据怎么才不是自证循环

难点：cron 的期望值如果用被测代码自己的 `calendar` 逻辑算，就是自证。所以分三层：

| 层 | 做法 |
|---|---|
| 1. 裁判先自证 | `cron_diff.py --selftest`：7 个已知答案（闰年月末、月初周六、月末周日、第 2 个周三、最后一个周五）必须先算对 |
| 2. 第二实现对账 | 裁判**换算法**：工作日用"前后各走一遍取近的"（而不是分类讨论）、`n#k`/`nL` 用逐日朴素枚举；23 个用例逐条比对 → **23/23** |
| 3. 单元测试内置对账 | `tests/test_cron_extended.py` 里再写一份独立实现，取 6 跳 × 10 个表达式逐条比对（不是只比数量） |

取 6 跳而不是 24 跳，是因为 `cron_next` 只扫 366 天：月级表达式 24 跳会撞窗口边界，
那时"数量不同"是窗口差异不是算错——**判据只能比两边都覆盖到的那一段**。

### 34.5 我自己写错的四次（诚实记录）

这轮最大的时间开销不是写功能，是抓自己的测试 bug。值得记下来：

| 错误 | 表现 | 教训 |
|---|---|---|
| 把 `3#2` 写进**日**字段位置 | 工具报"扩展写法只能用在对的字段"——**工具是对的** | 新增语法先确认字段归属再写用例 |
| 裁判把日字段的 `13` 当"星期 13" | 裁判算出空集，反诬工具 | 日字段=字面日期，周字段=星期编号，两套解析不能混用 |
| 期望 `0 0 29 2 *` 的第二次触发在 2028 年 | 与 366 天窗口冲突 | 先读工具的边界，再写期望 |
| 把 `0 9 1 * 1` 当成 AND 用例 | 日与周都受限 → 标准语义是 OR | 语义用例必须两边都受限才证明得了 |

四个错误里有三个是"**我先入为主，工具是对的**"。所以第 34.4 节的第 1 层（裁判先自证）
不是形式主义：没有它，我无法区分"工具错了"和"我期望错了"。

### 34.6 门禁

| 位置 | 内容 |
|---|---|
| `dah/kit/timeops.py` | `_day_of_month_days` / `_day_of_week_days` 按月解析扩展写法 + `_nearest_weekday` / `_last_weekday`；`cron_next` 按标准 cron 处理日/周 OR；`CRON_EXT_HINT` 供错误提示与 help 共用同一份文本 |
| `data/audit_correctness.py` | 47 → **57** 条差分用例（新增 10 条 cron 扩展，期望值全用 `calendar` 独立算） |
| `tests/test_cron_extended.py` | **30** 条：裁判自证 1 + 定点 13 + 诚实失败 7 + 暴力对账 10（内置第二实现） |
| `docs/DAH_DISPATCH.md` | 重生成（`cron` 的子命令描述与要点变了），`gen_dispatch_doc.py --check` 通过 |
| 回归 | `audit_correctness` 57/57、`verify_help_matrix` 91 查询、`audit_params`/`audit_coverage` 0 缺陷、`audit_prompt_surface` 0 缺陷 |

### 34.7 诚实边界

- 仍是**5 段**表达式：秒级 cron（6 段）不支持；`L-n`（月末往前数 n 天）未做。
- `nW` 只接受**单值** n（`1-5W`、`L-3W` 这类不认）；`W` 的语义按 Quartz 文档，不保证与本机
  `croniter` 版本逐字节一致（本机没装 croniter，所以没有第三方对账，只有"另一套自写算法"对账）。
- 扫描窗口仍是 **366 天**：`0 0 29 2 *` 从 2025-03 起会诚实失败并说明"未来一年内没有"。
- 性能：最坏情况（如 `0 0 1#5 2 *`）要逐分钟扫满 366 天 ≈ 52.7 万次迭代，实测仍在百毫秒级；
  没有做"跳到下一天"的优化，因为先要有正确性判据再谈优化。
- 日/周 OR 语义与 Quartz（要求其中一个写 `?`）不同；如果你依赖 Quartz 的严格含义，
  显式把不用的一边写成 `?`，两种解释下结果一致。

## 35. 工具答得了，模型却用不上：排期意图的路由与翻译（2026-11-24 第十八轮）

### 35.1 起因：五句真实任务，只有一句能用

`time cron` 补上扩展语法后，我用真实说法试了 5 句（`dispatch({"task": ...})`，不指定 action）：

| 任务 | 原来的结果 | 问题 |
|---|---|---|
| 每月最后一个工作日 9 点提醒我 | `time` → **返回当前时间** | 路由对了、子命令错了（默认 `now`），**看起来成功其实答偏** |
| 每个季度末最后一个周五开复盘会 | `recall` → 「教训 0 条」 | 路由到完全不相干的 action |
| 每 15 分钟跑一次采集 | `help` 失败「没能路由出 action」 | 带数字的说法进不了关键词表 |
| 下个月第三个周三交报告 | `help` 失败 | 同上（而且 N 是中文数字） |
| 帮我算未来 5 次每月最后一天是几号 | `help` 失败 | 同上 |

第一行是最糟的一种：**`ok=true`、结论写着"当前时间"，而用户问的是排期**。
这属于「工具做对了功能，但模型拿到的是错的那一层」——和第 32 节（可见性）同一类病，
只是发生在**入口**而不是出口。

### 35.2 两层修法

| 层 | 位置 | 做法 |
|---|---|---|
| 路由 | `classify()` + `timeops.schedule_signal()` | 关键词表枚举不出「每 15 分钟」「第 3 个周」，所以加**模式判据**：命中给 `time` 加 3 分。宁可漏（返回 0，退回原路由），不要误伤 |
| 翻译 | `_now_cmd`（默认子命令上的兜底） | 检测到排期意图就调 `schedule_from_text()` 翻成 5 段 cron，跑 `cron_next`，并把**推断依据写进正文** |

两条硬约束：
1. **不许劫持**：显式传了 `sub` 或 `expr` 时一律不动；不涉及排期的说法（"现在几点"、"差几分钟下班"）必须原样走老路；
2. **不许猜**：认不出具体规则就返回空，退回原来的诚实失败；能翻但口径不精确时（例如"下个月"）必须在说明里写出来。

### 35.3 翻译表（确定性映射，不做模糊匹配）

| 说法 | 表达式 |
|---|---|
| 每月最后一个工作日 9 点 | `0 9 LW * *` |
| 每月最后一天 10 点 | `0 10 L * *` |
| 每月 15 号 | `0 9 15 * *` |
| 每月第三个周五 | `0 9 * * 5#3` |
| 每月最后一个周五 | `0 9 * * 5L` |
| 每 15 分钟 | `*/15 * * * *` |
| 每隔 2 小时 / 每小时 | `0 */2 * * *` / `0 * * * *` |
| 每天下午 6 点半 | `30 18 * * *` |
| 工作日早上 9 点 | `0 9 * * 1-5` |
| 每周一三五 8:30 | `30 8 * * 1,3,5` |
| 每个季度末最后一个周五 | `0 9 3,6,9,12 * 5L` |
| 每季度初 1 号 | `0 9 1 1,4,7,10 *` |

### 35.4 三个坑（都是实测撞出来的）

| 坑 | 表现 | 处理 |
|---|---|---|
| **上午/下午没换算** | 「每天下午 6 点半」翻成 `30 6 * * *`（06:30） | 识别 凌晨/早上/上午/中午/下午/傍晚/晚上/夜里；`中午` 也是 +12 |
| **中文数字** | 「第三**个**周三」的 N 是"三"，我第一版只写了 `[1-5]` 拉丁数字 → 路由不到 | `_KTH_CHARS` 同时认 `一二三四五` 与 `1-5` |
| **「下个月」表达不了** | 5 段 cron 没有"仅下个月"的概念 | 按每月口径给，并在说明里写「表达式是每月口径；只要下个月的话请自行筛掉多余的」 |

第三条是这一节最想强调的：**能力边界要写在输出里**，而不是留给使用者猜。
`ok=true` + 一句"这是每月口径"比默默给一个看似精确的答案诚实得多。

### 35.5 门禁

| 位置 | 内容 |
|---|---|
| `dah/kit/timeops.py` | `schedule_from_text()`（12 条规则 + 季度口径）、`schedule_signal()`（7 条模式）、`_schedule_payload()`；`_now_cmd` 里只在**没有显式 sub/expr** 时兜底 |
| `dah/toolgroup.py` | `classify()` 里把模式信号并入 `time` 打分 |
| `tests/test_schedule_intent.py` | **36** 条：翻译 12 + 季度 2 + 上午下午 5 + 缺时刻 1 + **不许劫持 7** + 信号 5 + 口径说明 2 + 路由 2 |
| `scripts/bench_trigger.py` | 46/46 仍全命中（加关键词+模式分没有把原来的路由打乱） |

### 35.6 实测前后

| 任务 | 前 | 后 |
|---|---|---|
| 每月最后一个工作日 9 点提醒我 | `time` 返回当前时间 | `0 9 LW * *` + 未来 3 次触发 |
| 每个季度末最后一个周五 | `recall` 教训 0 条 | `0 9 3,6,9,12 * 5L` |
| 每 15 分钟跑一次采集 | `help` 失败 | `*/15 * * * *` |
| 下个月第三个周三交报告 | `help` 失败 | `0 9 * * 3#3`（注明每月口径） |
| 每天下午 6 点半备份 | `help` 失败 | `30 18 * * *` |
| 现在几点 / 差几分钟下班 | 正常 | **不变**（未被劫持） |

### 35.7 诚实边界

- 只做**确定性**映射：认不出规则就返回空，不猜。因此「明天早上提醒我」「3 天后」这类**相对时间**
  仍不支持（那是 `time add` 的活，没有接到排期翻译里）。
- 「每季度」只能表达成季末（3/6/9/12）或季初（1/4/7/10）两种口径，不是真正的季度周期运算。
- 「下个月 / 下季度」这类**限定到某个周期**的说法无法用 5 段 cron 表达，只能给周期口径并注明。
- 时区：翻译不处理时区，`cron_next` 用 `params.now` 的时区；跨时区排期请显式传 `now`。
- 只影响「**没传 sub**」的调用路径：显式 `sub=cron` 的行为完全不变（这是有意的，避免劫持）。

## 36. `data convert`：以为是功能缺失，其实是验证缺失（2026-11-24 第十九轮）

### 36.1 起因：我自己记错了矩阵

以为 `convert` 只支持 json→csv、csv→yaml、toml→json 三格。读实现才发现是 **4×4 全矩阵**——
缺的不是功能，是**验证**：差分审计里只有 3 格被覆盖过。于是这轮先补验证，再让验证去挖 bug。
结果一验就挖出两个真缺陷（都不是"少支持一种格式"这种表面问题）。

### 36.2 两个真 bug

| # | 缺陷 | 表现 |
|---|---|---|
| 1 | **自动识别是死逻辑** | 原代码 `if starts with { or [ → json`，紧接着 `elif starts with [ → toml`——第二支**永远走不到**。于是带表头的 TOML（`[server]` 开头）被判成 JSON，直接失败：`源不是合法 JSON：Expecting value: line 1 column 2` |
| 2 | **非 JSON 原生类型直接崩** | YAML 里 `date: 2024-01-31` 被 PyYAML 解析成 `datetime.date`，`json.dumps` 抛 `TypeError: Object of type date is not JSON serializable`；`!!binary`（bytes）同样。工具报的是「内部异常 + traceback」，用户拿不到数据 |

第 2 条在真实配置里非常常见（带日期的 YAML），不是边角料。

### 36.3 修法

**自动识别改成"按能否解析判断"**（`_detect_format`），并且把**依据写进结果**：

| 顺序 | 判据 | 为什么这个顺序 |
|---|---|---|
| 1 | 以 `{`/`[` 开头且 `json.loads` 成功 | JSON 语法最严格，不会误吞 |
| 2 | `tomllib.loads` 得到非空 dict | 覆盖 `[表头]` 与 `k = v` 两种形态 |
| 3 | 首行有分隔符、列数 ≥2 且各行一致 | 必须排在 YAML 前：否则 `a,b` 会被 YAML 当成标量 |
| 4 | YAML 能解析成 dict/list | 必须要求 dict/list，否则 `a = 1` 会被 YAML 当字符串 |

**类型归一化**（`_jsonable`）统一在渲染前做，并统计"改了几处"：

| 原类型 | 归一化 | 例子 |
|---|---|---|
| date/time/datetime | ISO 字符串 | `2024-01-31` / `2024-01-31T10:30:00` |
| bytes/bytearray | base64 文本 | `!!binary aGVsbG8=` → `aGVsbG8=` |
| 非字符串键 | 字符串键 | `{1: "a"}` → `{"1": "a"}` |
| set/tuple | 数组 | — |

正文里会写一行：`类型归一化：日期时间转 ISO 字符串 2 处（目标格式装不下这些类型，已换成等价文本）`。
不写的话，模型拿到的是"看起来正常、其实类型变了"的结果——比报错更难发现。

### 36.4 顺带补的诚实说明

`csv → json` 的数值会变字符串（CSV 本身不带类型）。这原来**一声不响**，现在正文第一屏就有：
`CSV 无类型信息：数值/布尔按文本保留（要真数值需在下游或源里标明类型）`。

同一类原则在上一节（cron 的"下个月只能给每月口径"）也用过：**能力边界要写进输出**，
而不是留给使用者猜。

### 36.5 门禁

| 位置 | 内容 |
|---|---|
| `dah/kit/dataops.py` | `_detect_format()`（4 层判据，带依据）、`_jsonable()`（递归归一化 + 计数）、`_convert` 输出里写识别依据/归一化/CSV 类型说明 |
| `tests/test_data_convert.py` | **22 条**（19 跑 + 3 跳过同格式）：3×3 往返结构一致、四种格式自动识别、非原生类型归一化与说明、CSV 类型限制说明、TOML 顶层数组诚实拒绝、`out` 落盘与 `content` 一致 |
| `data/audit_correctness.py` | 57 → **60** 条：新增 `data-convert-toml-detect`（TOML 自动识别）、`data-convert-yaml-date`（日期→ISO+说明）、`data-convert-csv-typeloss`（类型丢失说明） |

回归：`audit_correctness` 60/60、`DAH_DISPATCH.md` 重生成且 `--check` 通过、
参数面/覆盖/help 矩阵/提示面全部 0 缺陷。

### 36.6 诚实边界

- 自动识别是**启发式**：一份"既能当 YAML 又能当 TOML"的文本（罕见）会按上表顺序取先命中的那个，
  拿不准时**显式传 `from`** 更稳（结果里也这么提示）。
- 归一化是**有损**的：date→ISO 字符串后再转回 YAML 得到的是字符串，不是原始 `date` 类型；
  bytes→base64 同理。要"原样往返"的场合不能用 `convert`（这类需求本来就跨格式不可表达）。
- `csv` 目标仍要求"对象数组"；单层 dict 会被包成一行，嵌套 dict 的值会被写成 Python repr（未特别处理）。
- 只验了 3 种结构化格式两两互转 + CSV 单向两例；**没有**覆盖 `data.yaml`（多文档/锚点）、
  `toml` 的日期类型（tomllib 支持）、以及超大输入的截断行为。

## 37. 中文串被吞掉：`decode strings` 只认 ASCII 的 26 个字节（2026-11-24 第二十轮）

### 37.1 起因：按 action 统计"验证覆盖"，找出最大的空白

这轮先做了一次元审计：把每个 action 的**差分用例数 / 覆盖探针数 / 子命令数**拉成一张表。
结果 `decode` 最刺眼——**44 个子命令、0 条差分用例**。而 AGENTS.md 里把它写成
「乱码/未知格式/压缩包/base64/hex/加密壳/APK/ELF/资源表/dex」的主场：
一旦它算错，代价比其他 action 都大。于是挑其中**有客观裁判**的子命令补差分，
补的第一条就把一个真缺陷顶出来了。

### 37.2 缺陷：中文串整段丢失，而且丢得很难看

`forensic.extract_strings` 原来只认两件事：
- `32..126` 的**单字节** ASCII；
- 高字节为 0 的 UTF-16LE（即"英文的 UTF-16"）。

实测（改之前）：

| 输入 | 期望 | 实际 |
|---|---|---|
| `这是中文UTF8串测试`（UTF-8） | 整串 | 只捞到 `UTF8`（夹在中间的 ASCII 片段） |
| `中文串测试在这里`（UTF-16LE） | 整串 | **一条都没有** |
| `确认，继续。`（UTF-16LE，含全角标点） | 整串 | 无 |

对中文环境（注册表字符串、`.lnk`、Office XML、PE 资源）这是硬伤：
工具号称"提取可打印串"，中文用户拿到的是碎片。

### 37.3 改字符级扫描后，探针当场抓出两个新问题

改法是"按字符扫而不是按字节扫"（UTF-8 多字节 + UTF-16 码元）。但第一版立刻被探针打回：

| 新问题 | 实测表现 | 处理 |
|---|---|---|
| **噪声刷屏** | 64KB 随机数据吐出 **309 条**假 CJK 串（UTF-16 的 BMP 里"可打印"码位太多） | 宽字符只在显式 `mode=utf16` 开启；并要求 2 字节对齐、同一文字家族 |
| **误读** | 纯 ASCII 字节按 UTF-16LE 读**必然**像 CJK（`'h','e'` → `0x6568` = '敨'），于是 `hello_world_foo` 被读成 `敨汬…` | 含非 ASCII 的 utf-16 命中若与已识别的 ASCII 段重叠则不采信（影子去重） |

第三轮又发现两个**过度收紧**造成的漏报，都是真串：

| 漏报 | 原因 | 处理 |
|---|---|---|
| `HELLO 中文 mixed`、`确认，继续。` | "整段必须属于同一个 Unicode 区段"太严：全角标点属于另一个区段，中英混排更是常态 | 改成"**CJK 家族内允许混排**"（cjk / cjk-ext-a / cjk-punct / kana / hangul / fullwidth / ascii 可共存） |
| `IMARKER_UTF16` 这类紧邻 ASCII 串的真命中 | 影子去重把所有 utf-16 命中都压了 | 只对**含非 ASCII 字符**的命中做影子判定（纯 ASCII 的窄命中是真的） |

最终噪声：**64KB 随机数据 → 3 条含非 ASCII 的命中**（第一版是 309 条，1KB 数据时为 0 条）。

### 37.4 顺带修的审计诚实问题

补差分时发现可见性审计一直**静默跳过一条**：语料里写着 `text wrap op=dedupe_lines`，
但这个算子根本不存在（可用算子是 `width/indent/strip/noblank/squeeze/upper/…`）。
也就是说第 32 节那句「45 个调用、0 疑似」实际只覆盖了 **44 个**。

- 语料改成真实算子 `squeeze`；
- 审计里**跳过 = 缺陷**（原来只是计数，exit code 不受影响）；
- 测试补一条"语料不许有跳过"，并让测试环境与 runner 一致（runner 会 chdir 到沙箱，
  测试没 chdir，导致写类用例被允许根拒绝、反而伪装成"语料参数不对"）。

### 37.5 门禁

| 位置 | 内容 |
|---|---|
| `dah/forensic.py` | `is_text_char()` 文本字符白名单、`_scan_utf8_text()`（字符级 + 连续宽字符约束）、`_scan_utf16le_text()`（窄/宽两档）、`_scan_ascii_only()`（保留 `mode=ascii` 原语义）、`_drop_shadowed()` / `_dedupe_overlaps()` |
| `tests/test_decode_strings.py` | **15 条**：UTF-8 中文整串/混排/日韩文、UTF-16 中文（纯/混排/全角标点）、英文 UTF-16 兼容、纯 ASCII 不许误读、邻接真命中不许误杀、**噪声上限**（64KB ≤20 条、1KB ≤2 条）、offset 排序、`mode=ascii`、`min_len`、任意字节不抛异常 |
| `data/audit_correctness.py` | 60 → **67** 条：新增 decode 批次 7 条（hash 对 hashlib/zlib、熵两端值对 Shannon、UTF-8 中文、UTF-16 中文、PNG 尺寸对 struct、XOR 对已知明文、魔数识别含"不完整签名不许硬认"） |
| `data/audit_visibility.py` | 语料修正 + 跳过升级为缺陷 |
| `dah/toolgroup.py` | `strings` 的证据行改成如实描述（原来写「ASCII + UTF-16LE 交叉提取」已经不准） |

回归：`audit_correctness` 67/67、`audit_visibility` 45/45 无跳过、`decode` 相关测试 145 条全过、
参数面/覆盖/help 矩阵/提示面全部 0 缺陷。

### 37.6 诚实边界

- UTF-16 **宽字符**抽取天生有歧义（ASCII 字节按 UTF-16 读必然像 CJK），所以只放在显式
  `mode=utf16` 下，且结果属于"线索级"：仍可能出现少量噪声，需要用 `params.query` 过滤。
- 字符白名单只覆盖常见文字区段（CJK/假名/谚文/全角/西里尔/阿拉伯/希伯来/拉丁扩展）；
  泰文、天城文等未列入，会被当作"非文本"跳过。
- 没有做 UTF-16BE、UTF-32、GBK/GB18030 的识别：非 UTF-8 的中文二进制（常见于老工具/游戏资源）
  仍然提不出来，需要先 `decode(decode)` 转码再 `strings`。
- 噪声阈值（64KB ≤20 条、1KB ≤2 条）是**实测经验值**，不是理论上界；换随机种子可能略有浮动。

## 38. `doc` 写出来的文件打不开吗：OOXML 结构 + 往返 + 变异（2026-11-24 第二十一轮）

### 38.1 起因：又一处"0 条差分"的大面

按 action 统计验证覆盖（第 33 轮起的做法），`doc`（8 个子命令）也是 0 条差分用例。
而这一类缺陷比别处更阴——**文件损坏是静默失败**：工具返回 `ok=true`，用户双击文档才看到
「文档已损坏/内容有问题」。没有 Office/LibreOffice 可用（本机无 `soffice`），
所以这轮用 stdlib 把判据建起来：`zipfile` + `ElementTree`。

### 38.2 补的第一条用例就抓到真缺陷：标题被整段丢弃

`write-docx` 传：

```json
{"sections": [{"heading": "第一节", "body": "甲内容"}]}
```

返回 `ok`、说「已写 …（3 段）」，但打开 `word/document.xml` 里**只有正文，没有「第一节」**。
根因：代码只认 `section["title"]`，`heading` 被**静默忽略**。

为什么这不是"用户写错了"：`heading` 是这类 API 最自然的键名（读接口返回的也是段落/标题结构），
而静默忽略的结果是 `ok=true` + 内容缺失——最坏的组合。

三处修正：

| 修正 | 内容 |
|---|---|
| 认同义词 | 标题 `title/heading/h/name/标题`；正文 `body/text/content/…`；要点 `bullets/items/list/points` |
| 丢内容必须说 | 某段落没有任何可识别键 → 正文里给 `⚠ 第 N 段没有任何可识别的内容键（可用：…）` + 「下一步」 |
| 全部认不出时失败要点明 | 原来只回「没有内容」，现在回「sections 里有内容，但键名都没被识别：第 1 段 …」 |

### 38.3 顺带修的第二处：标题样式根本没生效

`document.xml` 里写了 `<w:pStyle w:val="Title"/>`、`Heading1`、`ListParagraph`，
但包里**没有 `styles.xml`**——这些样式不存在，Word/Office 会静默回退成正文样式。
文件能打开、内容也在，但「标题」看起来和普通段落一模一样：隐性降质，最难发现。

修法：补最小 `word/styles.xml`（Title / Heading1 / ListParagraph 三条样式，含加粗与字号）、
`word/_rels/document.xml.rels`（指向 styles）以及 `[Content_Types].xml` 里的 styles 声明。

另有一处诊断误导：拿 docx 或随便一个 zip 去 `sub=pptx`，原来一律说「pptx 里没有幻灯片」
（会让用户以为自己的文件是空的）。现在先判断包里有没有 `ppt/presentation.xml`，
没有就说「这不是 PowerPoint 文件」。

### 38.4 判据：结构 + 往返 + 变异

`data/verify_office.py` 七项检查：

| 检查 | 判据 |
|---|---|
| xlsx 结构 + 往返 | 必需部件齐全、XML 可解析、content-types 声明完整、rels 目标存在；再用**独立**的 stdlib 解析器读回单元格，与写入值逐格比对 |
| docx 结构 + 往返 | 同上 + 标题/正文逐个在段落里（这条直接守住 38.2 的缺陷）+ styles 关系齐全 |
| 认不出的键名必须告警 | `dropped_sections` 非空且正文有 ⚠ |
| md2html 结构 | `<h1>/<li>/<strong>/<code>/<table>` 五种标签都在 |
| 手搓 PDF 文本提取 | 按 PDF 规范写未压缩内容流的最小文件，必须提出 `Hello PDF from DAH`（另一条实现路径当裁判） |
| pptx 误格式诊断 | 假 pptx 必须被判成「不是 PowerPoint 文件」 |
| convert 内联 text 指路 | 给 `text` 时不许只说缺 path，要指路 `md2html` |

**判据必须有牙**：`tests/test_doc_office.py` 里五条变异测试——删 `[Content_Types].xml`、
写坏 XML、rels 指向不存在的部件、删 styles.xml、传非 zip 文件，每种都必须被抓到。
没有这一层，「全部通过」可能只是判据太松。

### 38.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_office.py` | 七项检查，退出码 0/1；`--verbose` 给细节 |
| `tests/test_doc_office.py` | **12 条**：全项通过、heading 别名、未识别键告警、styles 部件、xlsx 往返、PDF 提取、五种变异、验收接线与分母一致 |
| `data/audit_correctness.py` | 67 → **71** 条：doc 批次 4 条（xlsx 单元格往返、docx 标题不许丢、md2html 结构、手搓 PDF 提取） |
| `scripts/acceptance_v02.py` | 新增 `office` 项并进 `hard_names`；`step_total` 18 → 19（并加测试防止分母再次漂移） |

### 38.6 诚实边界

- 只验**结构合法 + 内容一致**，**不验渲染效果**：没有 Office/LibreOffice 可用，
  "在 Word 里长什么样、分页对不对、表格边框有没有"这类问题这套判据答不了。
  所以 38.3 那个 styles 缺陷是靠"读 XML 看引用是否存在"发现的，不是靠肉眼看文档。
- 只覆盖 `write-xlsx` / `write-docx` 的常见形态（二维数组、对象数组、sections 段落/要点）；
  合并单元格、图片、页眉页脚、多工作表、公式都不支持也不验。
- `pptx` 只读不写；PDF 只提可解文本流（扫描件/CID 字体提取不出来，属已知边界）。
- `convert` 是**文件**转换器，内联文本要走 `md2html`（现在失败信息会直接指路）。

## 39. 抓网页这条路：gzip 从没解压过，正文被拍成一行（2026-11-24 第二十二轮）

### 39.1 起因：`net` 也是 0 条差分

按覆盖缺口挑到 `net`（8 个子命令、0 条差分）。它是**模型抓网页的唯一入口**，
出错方式是静默的：工具返回 `ok`，模型拿到的东西已经变形了，谁也不会怀疑工具。

难点是没有外网也能验：`net html`/`links` 只吃 URL，所以起一个本地 HTTP 服务
（`127.0.0.1` 随机端口）当裁判，用**服务端真实行为**（发 gzip、发 `charset=gbk`、发 404）
验证客户端。这条路顺便把一个安全前提验了：DAH 允许访问本机地址。

### 39.2 三个真缺陷（同一类根因：HTTP 头大小写）

`_header_pairs` 把响应头原样保留（键是 `Content-Type`），但下游 `_decode_content`、
`_charset`、`_get` 全部按**小写键**取值。后果按严重程度排：

| # | 后果 | 说明 |
|---|---|---|
| 1 | **gzip 响应不解压** | 真实网站绝大多数发 `Content-Encoding: gzip`。不解压意味着 `net get`/`net html` 拿到的是压缩后的二进制。变异测试实测正文变成 `\x1f\x8b\x08…` |
| 2 | charset 读不到 | `_charset` 永远返回空，中文 GBK 页面只能靠猜（这次猜对了是运气，不是设计） |
| 3 | `net get` 永远显示「类型：未知」 | 这个最容易被发现，也最容易被当成"无所谓" |

修法一行：`_header_pairs` 把键统一小写（HTTP 头本来就大小写不敏感，这也是各语言的通行做法）。

### 39.3 正文抽取：结构被拍平，表格内容整段消失

第二个缺陷在 `_parse_html`：`body = " ".join("".join(text_parts).split())`——
所有文本块用空格拼成一行。实测：

```
<h1>主标题</h1><p>第一段</p><p>第二段</p><ul><li>项一</li><li>项二</li></ul>
→ "主标题 第一段 第二段 项一项二"
```

两处后果：
- **块边界全丢**：两个列表项粘成「项一项二」，段落连成一片；
- **表格内容完全不进正文**：`handle_data` 里在单元格内只写 `_cell_parts`，而 `</td>` 时只把
  文本塞进 `rows`，正文里没有——`net html` 的正文看不到任何表格数据。

修法：
- 加块级标签集（p/div/li/tr/h1-h6/br/table…），在起止处插换行标记，最后按行归一化；
- 单元格文本在 `</td>` 时**同时**进正文，用 ` | ` 分隔（信息不丢，`links` 仍给结构化行）。

修完后同一段 HTML 得到：

```
主标题
第一段
第二段
项一
项二
列A | 列B
1 | 2
```

### 39.4 门禁与"有牙"

| 位置 | 内容 |
|---|---|
| `data/verify_net.py` | 7 项检查（Content-Type / gzip / charset / 块结构+表格 / 实体+script剔除 / 链接与表格行 / 坏 HTML 与 404），自带本地 HTTP 服务 |
| `tests/test_net_verify.py` | **10 条**：7 项单点 + **2 条"判据有牙"**（把响应头改回原大小写、把正文改回拍平，检查必须报错）+ 全项通过 |
| `scripts/acceptance_v02.py` | 新增 `net` 项并进 `hard_names`；`step_total` 19 → 20（有测试守着分母） |

"有牙"这两条是这轮的重点：**没有它们，"7 项全过"可能只是判据太松**。
实测把 `_header_pairs` 改回旧实现，检查立刻报出 3 条问题（含 `\x1f\x8b\x08…` 的原始 gzip 正文）。

### 39.5 诚实边界

- 只覆盖**本机 HTTP**（回环地址）：外网真实站点的 TLS、重定向链、HTTP/2、robots、限速、反爬
  都不在这里验；`net search` 依赖 SearXNG，本轮没碰（它的已知弱点在第 14 节记过）。
- 只验"文本是否被正确取出"，**不验可读性/排版还原**（不还原表格为 markdown、不保留标题层级）。
- 正文抽取仍是**启发式**：`<pre>`、嵌套表格、`<details>`、伪元素里的内容可能取不全或顺序有偏。
- charset 只在响应头声明时使用；没有声明时仍走猜测（`_decode_text` 的启发式），GB18030 极端字符可能出错。

## 40. 图片这条路：中文元数据看不见、透明像素被当主色（2026-11-24 第二十三轮）

### 40.1 起因：`media` 只有 1 条差分用例

按覆盖缺口挑到 `media`（8 个子命令、仅 1 条差分）。它产出的是**用户直接看的东西**——
主色、图表、转换后的图片——错得静默：没人会怀疑"主色"是工具算错的。

判据的关键是**自带另一套实现**：`data/verify_media.py` 里有一个独立的 PNG 编码器
（可指定 5 种行过滤器、多种色型）和独立解码器，不复用 `dah` 的解析代码。
否则就是自证循环。

### 40.2 三处真缺陷

| # | 缺陷 | 实测表现 |
|---|---|---|
| 1 | `exif` **只输出 13 个白名单标签** | 描述写着支持 `PNG eXIf/tEXt`，但一张带 `tEXt: Author=DAH test` 的 PNG 会回「EXIF 中没有可读字段」——元数据明明在，被静默丢弃 |
| 2 | **`iTXt` 完全没解析** | `iTXt` 是 UTF-8 文本块，中文元数据（`Comment=元数据测试`）都用它；不解析等于中文元数据永远读不到 |
| 3 | `palette` **把全透明像素算成主色** | 一张 3×1 的 RGBA 图（红不透明 / 绿半透明 / 蓝 alpha=0）会把看不见的 `#0000FF` 列成主色；问"这张图主色"得到一个不存在的颜色 |

三处的共同点还是同一个：**"说过的"与"做到的"不一致**（描述承诺 tEXt、白名单吞掉未知键、
alpha 通道被忽略）。

修法：

| 修正 | 内容 |
|---|---|
| 未知键不许丢 | `_format_exif` 先输出已知映射（补了 author/title/description/copyright），再把**剩下的键**按 `key：value` 列出（最多 12 个，超出说明还有几个） |
| 补 `iTXt`/`zTXt` | `iTXt` 按 UTF-8 解码（Chinese 元数据），`zTXt` 先 zlib 解压再按 latin-1 |
| 主色跳透明 | `_top_colors` 跳过 alpha=0；百分比分母用**可见像素**；结论里明说「其中 N 个全透明已跳过」 |

### 40.3 判据：十个检查 + 有牙

| 检查 | 判据（都有独立实现当裁判） |
|---|---|
| info 尺寸/位深 | 自造 7×3 RGB / 5×2 灰度 PNG、5×3 BMP → 工具报的必须一致；16bit 必须诚实失败 |
| 5 种行过滤器 | 同一张图用 filter 0/1/2/3/4 各编码一次，**主色结果必须完全相同**（这段最易写错） |
| 透明跳过 | RGBA 图里 `#0000FF`(alpha=0) 不许出现在主色；且必须报告跳过数 |
| 主色计数 | 16 绿 + 8 蓝 → 计数 16/8、占比 66.7%/33.3% |
| hash | 与 `hashlib.sha256` 逐字节一致 |
| 往返 | PNG→BMP→PNG **逐像素一致**（不是"体积差不多"） |
| chart SVG | XML 合法、含标题/标签、**存在两根柱子高度比 ≈ 7/3**（就是"与数值成比例"本身） |
| chart 极端 | 饼图全零 / 空数据 / 未知类型 都诚实失败并给下一步 |
| exif | `tEXt` 的 Author 与 `iTXt` 的中文都要读出来；无元数据时诚实失败 |
| 无 PIL 路径 | resize/crop/转 JPEG 要么成功（装了 PIL），要么给 pip 安装指引 |

`tests/test_media_verify.py` **13 条**：10 项单点 + 1 项全通 + **2 条"判据有牙"**——
把 `_format_exif` 改回白名单、把 `_top_colors` 改回无视 alpha，检查**必须报错**。

### 40.4 顺带确认：PNG 解码本身是好的

这轮一开始怀疑 `palette` 解 PNG 会错（5 种行过滤器 + 多色型最容易翻车），结果：
RGB/灰度/索引色/RGBA 全对，5 种过滤器结果一致，16bit/Adam7 诚实拒绝。
**没有 bug 也是一种结论**——但它必须是被验出来的，不能靠"看起来对"。

### 40.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_media.py` | 10 项检查 + 自带 PNG 编解码器（独立实现当裁判），退出码 0/1 |
| `tests/test_media_verify.py` | 13 条（含 2 条变异有牙） |
| `scripts/acceptance_v02.py` | 新增 `media` 项并进 `hard_names`；`step_total` 20 → 21 |

### 40.6 诚实边界

- 只验**纯 stdlib** 路径（PNG/GIF/BMP）：JPEG 需要 Pillow，本机没有，JPEG 的 EXIF（APP1）与
  主色都没验；`resize`/`crop` 同理只验"诚实失败"。
- 图像**质量**无从判断：无损往返能验"逐像素一致"，但 JPEG 有损压缩、缩放插值质量、色彩空间
  （sRGB/CMYK/广色域）都不在判据范围内。
- `chart` 只验结构与比例，**不验观感**（布局、留白、可读性靠人看）。
- 只覆盖 8bit 非隔行 PNG；Adam7 隔行与 16bit 明确不支持（诚实失败），APNG 动画帧未处理。

## 41. `sys`：把"程序不存在"报成"策略拒绝"，是最贵的一类误导（2026-11-24 第二十四轮）

### 41.1 起因：`sys` 也 0 条差分，而它错的方式最贵

按覆盖缺口挑到 `sys`（9 个子命令、0 条差分）。它和别的 action 不一样，两类错都不可接受：

| 类别 | 错了会怎样 |
|---|---|
| **安全边界** | `env` 打码失效 = **密钥泄漏**（还会落盘进 log 文件）；`exec` 白名单失效 = **安全边界破防** |
| **误导性数字** | 内存/磁盘/端口归属错了，排障会朝错误方向跑半天 |

### 41.2 抓到的真缺陷：环境问题被包装成安全问题

白名单（`EXEC_ALLOW`）里有 `echo`/`dir`/`type`/`set`/`ver`/`date` 这些名字——它们
**是 shell 内建，Windows 上没有独立可执行文件**。因为 `shell=False`，直启必然
`FileNotFoundError`。而旧代码在 `proc.run` 里把这种情况写进了 `policy` 字段：

```
结论：策略拒绝：启动失败：FileNotFoundError: [WinError 2] 系统找不到指定的文件
```

两处都不对：
1. **这不是策略拒绝**——它没被安全策略拦，是环境里没有这个程序；
2. 模型看到"策略拒绝"会以为被安全策略限制，于是**反复换参数重试**，而不是换方法。

修法三层：

| 层 | 改动 |
|---|---|
| `proc.run` | 新增 `error` / `error_kind` 字段（`not-found` / `spawn`），**不再**把启动失败塞进 `policy` |
| `safety` | 新增 `SHELL_BUILTINS` 与 `builtin_hint()`：认出内建就给出可操作建议 |
| `sysinfo._exec` | 按 `policy` / `timeout` / `error` 三分支分别给话术，并区分"内建"与"未安装" |

修完的实际输出：

```
echo  → 命令没有启动起来：找不到可执行文件：echo
        下一步：echo 是 shell 内建命令，没有独立可执行文件（argv 直启找不到它）。
                等价做法：写脚本用 python -c/-m，或用 file/text/sys 里对应的子命令
git   → 命令没有启动起来：找不到可执行文件：git
        下一步：用 sub=which 确认命令是否安装/在 PATH 上；或改用 python -c/-m 执行逻辑
```

（同机 `which git` 会明确回「未安装」，两条信息互相印证。）

### 41.3 判据怎么建：尽量对独立来源

| 检查 | 独立来源 |
|---|---|
| 内存总量/可用 | `ctypes.windll.kernel32.GlobalMemoryStatusEx`（系统 API） |
| CPU 核数 | `os.cpu_count()` |
| 磁盘容量 | `shutil.disk_usage()`，并额外验"已用+可用≈总量"（数字自相矛盾也算缺陷） |
| 端口归属 | **自己 `bind` 一个端口**，看能不能认到当前进程 PID（最有说服力的那条） |
| env 打码 | key 的**原文**是否出现在正文**和 data** 里（data 会落盘进 log，是更严重的泄漏面） |
| exec 策略 | `shutdown/format/cmd/powershell` 必须拒绝，且 `allow_any=true` 也绕不过 |
| exec 错误分类 | `echo` 必须是 `not-found` + 提到"内建"，**不许**出现"策略拒绝" |

### 41.4 两个"判据自己出错"的教训

1. **容差不能小于显示精度**：工具把 1907 GB 显示成「1.9 TB」（1 位小数），换算回 GB 的
   量化误差就有 ±51 GB。我一开始用 ±2 GB 去比，等于在量显示精度而不是准确性。
   现在容差跟着单位走（TB 档 ±60 GB，GB 档 ±2 GB）。
2. **变异测试必须打在真实分派点**：`sysinfo._SUB = {"env": _env, ...}` 在导入时把函数对象
   **冻结**了，所以 `monkeypatch.setattr(sysinfo, "_env", ...)` 完全不影响分派——
   那样的"有牙测试"什么都没验到（第一版就是这么写错的，测试通过是假绿）。
   改成 `monkeypatch.setitem(sysinfo._SUB, "env", ...)` 才真正生效。

第 2 条顺带揭出一件好事：打码其实做了**两处**（data 铸造 + 渲染），所以只败坏 data 层时
正文仍是遮住的。于是判据补上"data/log 层也不许有明文"——这比只验正文更严。

### 41.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_sys.py` | 9 项检查（env 打码 / exec 策略 / 错误分类 / 超时 / 内存 / 磁盘 / 端口 / which / proc） |
| `tests/test_sys_verify.py` | **13 条**：9 项单点 + 全项通过 + **3 条"判据有牙"**（启动失败混回 policy、打码失效、端口 PID 写错都必须被抓） |
| `scripts/acceptance_v02.py` | 新增 `sys` 项并进 `hard_names`；`step_total` 21 → 22 |
| `dah/kit/sysinfo.py` | SPEC 要点补一句"shell 内建如 echo/dir 没有独立 exe 不可直启"（help 里能看到） |

### 41.6 诚实边界

- 只验本机 Windows 形态：`clip`（剪贴板）未验（读写剪贴板会动用户环境，不适合放进自动门禁）；
  Linux/macOS 分支（`/proc`、`df`）完全没跑过。
- `exec` 的**白名单本身**是否合理没验（只验"破坏性命令被拒""内建被拒且说清原因"），
  `git` 不在本机 PATH 上，所以"白名单里但没装"这条路径是顺带撞到的。
- 内存/磁盘允许 ±0.5 GB / ±2 GB 或显示精度级误差：只说明"数字对得上"，不说明"统计口径
  与任务管理器一致"（缓存/共享内存的算法各家不同）。
- `proc` 只验"按名字过滤 + limit"，没验 PID 复用、权限受限进程（系统进程读不到内存值时怎么显示）。

## 42. `store`：静默变形的跨调用记忆（2026-11-24 第二十五轮）

### 42.1 为什么这个 action 值得单独验

`store`（8 个子命令、此前 1 条差分）是 Agent 的**跨调用记忆**：键值、队列、计数器都靠它。
它错的方式和别的 action 不同——**不报错，直接变形**：读到本该过期的值、队列顺序错乱、
计数从错误基数累加。上层 Agent 的行为跟着错，但没有任何失败信号。

这轮一共抓到 **5 处**真缺陷。

### 42.2 缺陷 1：prefix 没转义 LIKE 元字符（过滤静默失效）

```python
(prefix.replace("%", "") + "%",)          # 旧代码
```

SQL 的 `LIKE` 里 **`_` 是"任意单字符"**、`%` 是"任意串"。于是 `prefix="t_"` 变成模式 `t_%`，
把 `ttl0`（t + 任意字符 + …）也匹配上了。实测：

| 调用 | 旧结果 | 应有 |
|---|---|---|
| `list(ns, prefix="t_")` | **8 个键**（与不带 prefix 完全相同） | 只有 `t_a` |
| `list(ns, prefix="100%")` | `%` 被删掉，变成匹配 `100…` | 只有 `100%done` |

而且 `replace("%","")` 本身是"悄悄改用户语义"——用户要前缀 `100%` 变成了 `100`。

修法：新增 `_like_prefix()`，转义 `\`、`%`、`_` 后拼 `%`，SQL 里加 `ESCAPE '\'`。

### 42.3 缺陷 2：数字类型在往返中丢失

`_encode` 写入时把 `42` 标成 `number`，但读路径的 `_kind_of` **没有 number 分支**，
于是 `get` 把 `42` 当文本，`data.value` 变成字符串 `"42"`、正文标签从 `number` 变 `text`。
修法：`_kind_of` 补数字识别（`_NUMBER_RE`，支持 int/float/科学计数）。

修后 9 种类型全部往返保真：`42→int`、`3.5→float`、`-7→int`、`True/False→bool`、
`None→None`、`dict/list→原样`、`"文本"→str`。

### 42.4 缺陷 3：空队列 pop 报"成功"

```
DAH[store] ok ← 空队列 pop 也返回 ok
结论：<ns> 队列为空
```

同类的 `get` 取不到键是 fail、`del` 删不到键是 fail，只有 pop 报成功。模型看到 `ok=true`
会以为"弹出了一条"，实际什么都没拿到。修法：改为 `R.fail`，并给下一步
（push 或 op=size）。

### 42.5 缺陷 4：TTL 边界用严格小于 → 晚 1 秒才过期

```python
if expires and int(expires) < _now():      # 旧代码
```

`TTL=1` 时 `expires = T+1`，而 `T+1 < T+1` 为假，于是**整个 T+1 秒内都还能取到**——
"1 秒 TTL"实际能活 2 秒。改成 `<=`（到点即失效）。

这个 bug 是**测试跑出来的**：同一份代码单独跑通过、在 pytest 里跑失败，原因是恰好跨越秒边界。
也就是说旧写法会让"TTL 是否生效"随机通过——比稳定错更糟。

### 42.6 缺陷 5：`list` 会列出已过期键

`get` 说"已过期"，`list` 却把同一个键列出来。同一份数据两个答案，模型会以为键还在。
修法：`list` 的 SQL 加 `AND (expires=0 OR expires>?)`。

### 42.7 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_store.py` | 9 项检查：类型往返(9 种) / LIKE 转义 / TTL 边界 + list 一致 / TTL 覆盖 / 命名空间隔离 / 队列 FIFO / 计数器 / 1MB 与 confirm / 删除 |
| `tests/test_store_verify.py` | **14 条**：10 项单点 + 全项通过 + **3 条"判据有牙"**（不转义 LIKE、丢 number 分支、空 pop 报 ok 都必须被抓）+ 1 条 TTL 边界变异 |
| `scripts/acceptance_v02.py` | 新增 `store` 项并进 `hard_names`；`step_total` 22 → 23 |
| 校验器自清 | 跑完（含失败）清掉自己用过的 7 个命名空间，不让 `data/kit_store.db` 因门禁膨胀 |

### 42.8 诚实边界

- `store` 是**单进程 SQLite（WAL）**：多进程并发写的锁竞争、崩溃时 WAL 恢复、库文件损坏
  都不在判据内；`_connect` 用线程本地连接，跨线程共享行为未验。
- 只验语义，不验**容量与淘汰**：没有 LRU/TTL 自动清理，过期键会留在库里（惰性过期），
  库会不会无限增长未验。
- `queue` 只验 FIFO 与空 pop；没有优先级、延迟投递、重试/死信这类队列语义。
- `counter` 只验加减；没有原子性并发测试（单进程内 SQLite 事务保证）。
- 1MB 上限只验拒绝，没验刚好 1MB 的边界值。

## 43. 自进化链路有三个洞：读错键、无确认就删、无确认就改（2026-11-24 第二十六轮）

### 43.1 起因

`learn` / `recall` 此前 **0 条差分用例**，而它们承载的是"吸取经验"这条链路——
用户从第 3 轮就在问"它能不能吸取项目经验"。这轮验下来，三个洞一个比一个重。

### 43.2 缺陷 1：`recall experience` 永远回「0 条」

`_act_recall` 里：

```python
rows = result.get("rows") or result.get("experiences") or []      # 旧代码
```

而 `tool_experience` 的真实返回键是 **`trajectories`**（action=list）与 **`entries`**（action=search）。
两个旧键都不是真实键 → `rows` 永远空 → **结论永远「经验 0 条」**。

实测：`data/experience.db` 里有 **941 条轨迹 / 950 条经验**，`recall experience` 报 0。

后果比"少个功能"严重：模型问"有没有可复用的经验"，得到"0 条"，于是判定"没经验"，
下次照样从零试错——**自进化链路就断在这一行**。

修法：按真实键取（`entries` → `trajectories` → 兼容旧键），并区分渲染：

| 来源 | 字段 | 结论用词 |
|---|---|---|
| `list`（不带 query） | `traj_id` / `goal` / `task_type` | **轨迹** N 条 |
| `search`（带 query） | `exp_id` / `strategy` / `level` | **经验** N 条 |

不区分就会把轨迹叫成"经验"（同样是"说错话"）。修后实测：
`recall experience query=修复` → 经验 3 条（L2/L1 与策略都渲染出来）。

### 43.3 缺陷 2：`learn prune` 无确认即删

```python
result = experag.prune(keep=...)          # 旧代码：没有任何 confirm 检查
```

`experag.prune()` 本身也不接受"预演"参数，调了就是删。**实测一次调用把 953 条文档删到 800 条**。

这直接违反项目自己的规矩："删除进 data/trash/；`delete/clear/replace` 需 `confirm=true`"。

修法：
- `ExperRag.prune(keep, dry_run=False)` 新增 `dry_run`：只统计不删；
- `_act_learn` 的 prune 分支：**无 `confirm=true` 只预演**，输出
  「预演：保留 700 条，将删除 251 条（未执行）」+ 下一步说明怎么真执行；
- 顺手修了预演口径：`kept` 必须是"裁剪后会剩下"的数，否则会出现
  「keep=700 却说保留 800」的自相矛盾（第一版就写错了，被自己的判据抓出来）。

数据可恢复性也验了：被误删的索引文档可以用 `learn sub=index` 从 `experience.db` 重建
（实测 800 → 951 条，说明**索引是派生数据、源头没坏**）。

### 43.4 缺陷 3：`learn govern` 无确认即改

`ExperienceStore.governance()` 会把低价值经验标成 `deprecated`（写库），而 `_act_learn`
直接调用、没有确认。修法同上：加 `dry_run`，无 confirm 只报「治理预演：…将淘汰 N 条（未执行）」。

### 43.5 顺手修的死路

`recall lesson`（教训库）0 命中时只说「教训 0 条」。但教训库（`lessons.db`）和经验 RAG
（`experag.db`）是**两个不同的库**——教训库没有不代表经验库没有，而 `learn search` 往往能命中。
现在 0 命中会带一句：「经验 RAG 里可能还有——用 `learn sub=search query=…` 再查」。

**把一个死路变成下一步**，这是这轮最便宜的收益。

### 43.6 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_learn.py` | 9 项：capture→search 闭环 / recall 能读到 / prune 预演不删 / 预演口径 / govern 只报告 / **临时库**上 confirm 真删 / 0 命中指向 learn / index 与 stats 一致 / 未知 sub 诚实失败 |
| `tests/test_learn_verify.py` | **13 条**：9 项单点 + 全项通过 + **3 条"判据有牙"**（读错键、prune 门禁绊线、govern 门禁绊线） |
| `scripts/acceptance_v02.py` | 新增 `learn` 项并进 `hard_names`；`step_total` 23 → 24 |

**安全纪律**：破坏性路径（confirm 真删）只在 `data/trash/verify_learn/` 的临时库上验，
用户真实的 `lessons.db` / `experience.db` / `experag.db` 一条不动。

**绊线比"删了再数条数"安全**：确认门禁用 tripwire 验——记录底层 `prune` 收到的 `dry_run`
是 True 还是 False，零删除风险却能精确证明门禁存在。

### 43.7 又一次踩到同一个坑：变异要打在真实分派点

第一版"有牙"测试 patch 的是 `toolgroup._act_recall`，测试**通过是假绿**——因为 `dispatch`
走的是 `HANDLERS` 字典（导入时已冻结函数对象），patch 模块属性根本不影响分派。
第 37 轮在 `sysinfo._SUB` 上踩过同一个坑。改成 `monkeypatch.setitem(toolgroup.HANDLERS, ...)`
才真正生效。

**可以提炼成规则**：凡"注册表/分派表"结构，变异必须打在表上，不许打在模块属性上。

### 43.8 诚实边界

- `learn capture` 是**只追加**：探针每轮最多 +2 条文档（同内容会去重，第二次不再增长），
  没有"删单条轨迹"的接口；门禁会留下极少量探针数据。
- 只验"能不能搜到"，**不验检索质量**：FTS5 trigram 的中文召回、同义扩展、排序打分都不在判据内。
- `learn index` 只重建 experience + lesson 两个数据源，`pattern`（codebank）与 `technique`
  类文档会被**落掉**（重建后 kinds 只剩 experience）——这是实现文档里写明的行为，
  但意味着"重建会缩库"，本轮只记录、未改。
- `prune`/`govern` 的**淘汰策略是否合理**没验（只验"要确认、口径自洽"）。
- `recall lesson` 库当前是空的，所以"教训检索"这条路只验了空态与死路提示，没验命中态。

## 44. `code`：安全机制是好的，坏的是"知道原因却不告诉你"（2026-11-24 第二十七轮）

### 44.1 为什么必须先验它

`code`（13 个子命令）此前只有 1 条差分用例。它是编码 Agent 的主力，而且**承诺了三件与数据
安全直接相关的事**：

- "写改都带备份与语法校验"；
- "失败回滚"；
- "锚点歧义不改文件"。

承诺不成立不是"少个功能"，是**用户代码丢了**。所以这轮先验承诺，再谈别的。

### 44.2 好消息：安全机制确实可靠

| 承诺 | 实测 |
|---|---|
| 覆盖前备份 | 覆盖 `pkg/new.py` → 备份写到 `.dah_backups/20261124-...-new.py` ✓ |
| 语法失败回滚 | 写 `def broken(:` → 失败且**文件保持原内容**，报错里带真实 `SyntaxError` ✓ |
| 逃生舱 | `verify=false` 时确实写入（自担风险但可控）✓ |
| 锚点缺失 | `anchor-not-found`，文件不动 ✓ |
| 锚点歧义 | 出现 3 次 → `anchor-ambiguous`，**不改文件**，并提示 `occurrence` ✓ |
| occurrence 精准 | `occurrence=2` 只改第二处（`x = 1 / x = 2 / x = 1`）✓ |
| diff 坏上下文 | 整体失败，**任何文件都不写** ✓ |
| diff 写坏语法 | 整体回滚（`.py` 写后 `py_compile` 不过就还原）✓ |
| diff 绝对路径 | 拒绝（防路径穿越）✓ |
| 测试失败 | 诚实报「passed=1 failed=1 errors=0（exit=1）」+ 出错行 ✓ |

这套机制做得比预期好——所以本轮的价值不在"修坏掉的逻辑"，而在四处**话术缺陷**。

### 44.3 缺陷 1：结论说「b: not-found」，关键行说「失败：未知原因」

同一份结果出现两个互相矛盾的说明：

```
结论：code(apply) 失败：b: not-found
关键：
· 失败：未知原因        ← 明明知道原因
· b hunk 0/1
· 错：b: not-found
```

根因：结论行会看 `errors[]`，而关键行只读 `error`/`note`（apply 的原因在 `errors[]` 里）。
修法：抽出 `_code_fail_reason()`，**结论与关键行共用同一处取因逻辑**，不再各写一份。

### 44.4 缺陷 2：失败一律给同一句套话

所有失败都是：「要更多内容看 log；补充参数可换 sub；写改都带备份与语法校验」。
对 `apply` 报 not-found 这种具体失败，这句等于没说——模型只会反复换参数重试。

修法：新增 `_code_fail_next()`，按 **sub + 具体原因** 给建议。例如：

| 失败 | 现在的下一步 |
|---|---|
| apply not-found | "diff 头里的路径是**相对工作区根**解析的，当前根是 `<root>`；把 workspace 指到上层目录再试" |
| apply absolute-path | "diff 头里不能用绝对路径（安全策略）；改成相对 workspace 的路径" |
| write exists | "要覆盖请显式传 overwrite=true（会先备份到 .dah_backups/）" |
| patch anchor-not-found | "先 sub=read 看真实文本（注意缩进/行尾），再拿原样片段当 anchor" |
| patch anchor-ambiguous | "换更长的 anchor，或传 occurrence=1/2/3 指定第几处" |

判据里还专门验了「两种不同失败的下一步不能完全相同」——防的就是套话回潮。

### 44.5 缺陷 3：`apply` 的根相对语义不可发现

`apply` 的 diff 头路径是**相对工作区根**解析的，而 `path` 传一个绝对文件时，根会被取成**该文件的
父目录**（`_code_root` 的行为）。于是 `git diff` 风格的路径（相对仓库根）会静默变成 `not-found`，
而当时既不说"根是哪个"、也不说"路径要相对根"。

实测：传 `path=<repo-root>\data\trash\probe_code\rel.py` + diff 里写 `data/trash/probe_code/rel.py`
→ 被解析成 `probe_code/data/trash/probe_code/rel.py` → not-found，无任何提示。

修法：now 的下一步直接写明"路径相对根解析 + 当前根是 `<实际 root>` + 怎么改 workspace"。
（把 `_code_root` 对文件路径的推断行为改掉风险更大，本轮只做"让它可发现"。）

### 44.6 缺陷 4：成功后提示"先 dry_run"

`_act_code` 的 `next_` 结构是 `if timed_out / elif tested / else`，而 `else` **同时覆盖了成功与
一般失败**，于是 apply 成功落盘后仍提示"先用 dry_run=true 只看对齐结果…再落盘"——那是对失败说的。

修法：给成功单独一条分支，按 sub 说"怎么确认/怎么回退"：
- write/patch → "改完用 sub=test 或 sub=lint 确认；旧版本在 .dah_backups/ 下可回滚"
- apply → "每个文件都留了 .bak-dah 备份可回滚"

### 44.7 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_code.py` | 9 项：write 新建/拒绝覆盖/备份 · 语法回滚 + verify=false · patch 锚点三态 · apply 四态 · apply 语法回滚 · 失败文案一致 · 下一步具体性 · read/symbols/search · test 诚实计数 + lint |
| `tests/test_code_verify.py` | **13 条**：10 项单点 + 全项通过 + **3 条"判据有牙"**（关键行退化成"未知原因"、下一步退化成套话、回滚失效都必须被抓） |
| `scripts/acceptance_v02.py` | 新增 `code` 项并进 `hard_names`；`step_total` 24 → 25 |

**隔离纪律**：全部在 `data/trash/verify_code/` 的独立工作区跑，不碰仓库真实源码。

### 44.8 诚实边界

- 只验**安全语义与文案**，不验 `code` 的语义理解能力：`explain`（AST 结构解读）、`trace`
  （traceback 定位）、`refs`（符号引用）只做了冒烟级覆盖，没有对账。
- `test` 只验"失败时诚实计数"，没验标记解析的完整形态（skip/xfail/xpass/error 混排、插件输出干扰）。
- `apply` 的模糊对齐（`allow_offset`）只验默认值，没验跨 hunk 行号漂移的极端情形。
- 备份只验"存在"，没验"能按备份真正恢复"（`.dah_backups/` 无限增长也没清理机制）。
- Windows 之外的路径语义（`/` 开头、盘符、UNC）未验。

## 45. `context`：压缩时把事实丢了，还报告"没丢"（2026-11-24 第二十八轮）

### 45.1 为什么这个 action 必须验

`context`（8 个子命令）此前 0 条差分用例。它承载的正是"每轮压缩省 token"这条链路——
我自己每轮收尾都在调 `sub=round`。而它错的方式最阴：**压缩时把信息丢掉，还报告"没丢"**。

### 45.2 缺陷 1：认不出桶的事实被静默丢弃

`_rp_impl` 里的分桶循环：

```python
bucket = _rp_classify(sentence, kind_hint)
if not bucket:
    continue                    # ← 旧实现：静默丢弃
```

而 `dropped` 只在**超预算裁剪**时 +1，归类失败**不计**。实测：

```
12 条纯叙述事实 + budget_chars=800
→ 压缩块只有 74 字符（只留了 1 条），dropped=0
```

也就是说：模型把整轮摘要写进去，**11 条消失，而工具说"没丢任何东西"**。

修法：加兜底桶 `其它`——`_rp_classify` 返回空串时收进 `其它` 而不是丢弃。
`ROUND_BUCKETS` 变 6 个，`ROUND_DROP_ORDER` 里 `其它` 排在第 2（仅次于「本轮」先被裁）。

修后同一输入：`8 条 = 渲染 8 + 丢弃 0`，一条不丢。

### 45.3 缺陷 2：显式写了类别，工具却不认

`ROUND_DECISION_KEYWORDS` 里有 `"决定"`，**没有 `"决策"`**。于是：

```
"决策：不再用 playwright，改本地 HTTP fixture"  → 归不进任何桶 → 落进兜底桶
```

用户已经把类别写在句首了，工具还要靠猜——这比猜错更糟。修法：新增**句首桶名直判**
`ROUND_HEAD_BUCKET`（决策/决议/未决/结论 → 决策桶；坑/陷阱/教训 → 坑桶；改动 → 改动桶；
证据 → 证据桶），命中即用，不再走关键词猜测。

### 45.4 缺陷 3：空 `resume` 不说缺什么

没有 `.dah/state.json` 的工作区调用 `resume`：

```
结论：上下文包 0 行 / 0 字符（budget=1200），丢弃 3 段
```

`ok=True`，0 行，只说"丢弃 3 段"——不说是哪 3 段、也不说怎么补。看起来像"成功但没内容"。

修法：结论里**点名**丢弃的段名（`state、changed、lessons`），并且在 0 行时给专门的下一步：
"该工作区没有可恢复的上下文段（state、changed、lessons）：resume 需要 .dah/state.json
（bigproject 项目）或近期改动；只想恢复跨轮事实用 sub=pack，或先 sub=add 写入事实"。

### 45.5 判据的核心：记账不变量

这轮最有价值的产出不是三处修复，而是把"压缩不丢信息"变成一个**可验证的等式**：

```
渲染行数 + 丢弃行数 == 输入行数
```

- 差额 ≠ 0 → 有事实被静默吞掉（第 1 条缺陷正是被它抓出来）；
- 这条不变量与实现无关、与桶名无关，任何压缩策略都必须满足它。

其余 8 项检查：句首类别归桶、各档 `budget_chars` 都守住、相同输入逐字符一致（确定性）、
预算紧张时保 priority 0、`add → stats/search` 往返、`pack` 守预算、`resume` 能恢复
项目/阶段/下一步/里程碑、空 resume 必须解释。

### 45.6 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_context.py` | 9 项（含记账不变量） |
| `tests/test_context_verify.py` | **13 条**：10 项单点 + 全项通过 + **3 条"判据有牙"**（模拟静默丢事实、去掉句首直判、无视预算都必须被抓） |
| `scripts/acceptance_v02.py` | 新增 `context` 项并进 `hard_names`；`step_total` 25 → 26 |
| `tests/test_context_round.py` | 桶清单契约更新为 6 桶；桶顺序测试改为只校验**出现的**桶（空桶本就不渲染） |

### 45.7 诚实边界

- 只验 `round` / `pack` / `add` / `search` / `stats` / `resume`；`build` 与 `boost` 只做了冒烟级
  覆盖（`build` 的段收集器有 10 个数据源，逐个造数据才有意义）。
- **检索质量不在判据内**：FTS5 trigram 的中文召回率、同义扩展、排序打分都没验，只验"写进去能查回来"。
- `round` 的句子切分（`_rp_sentences`）与路径识别（`_rp_path_tokens`）是启发式：中文长句被切成
  多句、含斜杠的普通词被误判成路径，这些都不在判据内。
- `budget_chars` 下限被夹到 200（`_act_context` 的 clamp），本轮的判据覆盖了"夹取后仍守预算"，
  但**夹取本身仍不提示**（只影响极小预算的使用者）。
- 账本是 JSONL 追加：无压缩、无去重清理，长期增长与检索退化未验。

## 46. `file`：追加一次，文件多一层 `\r`（2026-11-24 第二十九轮）

### 46.1 为什么先验它

`file`（16 个子命令）此前只有 6 条差分用例，而它是**数据操作主力**：写、追加、删、移、批量替换。
这类操作错了不是"少个功能"，是数据损坏或丢失。

验下来确认闸、回收站、备份都靠得住；缺陷集中在**写入路径的编码与换行**上，而且**随调用次数累积**。

### 46.2 缺陷 1：`append` 每次多一层 `\r`

```
初始 'line1\nline2\n'  +  append 'line3\n'
实际 'line1\r\n\r\nline2\r\n\r\nline3\r\n'      ← 每个换行都变两层
```

根因是两处单看都"正常"、叠加就错的行为：

| 环节 | 行为 |
|---|---|
| `_write_utf8` → `path.write_text(text, encoding="utf-8")` | `newline=None` 在 Windows 上把每个 `\n` 翻成 `\r\n` |
| `R.read_text` | 读回时**不归一化** `\r\n` |

于是 `append` 的「读回（含 `\r\n`）→ 再翻一次」让 `\r\n` 变成 `\r\r\n`——**每追加一次多一层 `\r`**。
第 2 次是 `\r\r\r\n`，第 5 次就是 5 层。文件被逐步损坏，而且报 `ok`。

修法：`_write_utf8` 改成 `path.write_bytes(text.encode("utf-8"))`——**写什么就是什么**，不做换行转换。

### 46.3 缺陷 2：`append` 静默改编码

`append` 一律按 UTF-8 写回，于是 **GBK 文件追加后变成 UTF-8**。实测：

```
GBK 文件 中文第一行\n + 追加 中文第二行\n
→ 字节变 UTF-8，按 GBK 解码直接 UnicodeDecodeError
```

下游按 GBK 读会炸，而工具报"追加成功"。

修法：`append` 用 `R.read_text` **检测到的编码**写回（`data.encoding` 也报出来）；
只有编码不可用于写回时才退回 UTF-8 并说明。

### 46.4 缺陷 3：`copy`/`move` 遇目录，话术把人带偏

```
结论：这是目录不是文件：kit（列表用 sub=list）
下一步：检查 path 是否在允许根内、文件是否存在
```

文件**确实存在**（只是目录），下一步却让人"检查是否存在"——真实限制是 `copy`/`move` **只处理文件**。

修法：入口先判目录，给专门话术 + 替代方案：

```
结论：copy 只复制**文件**，不复制目录：subdir
下一步：要搬目录内容：用 sub=zip 打包（解包用 action=decode），或 sub=list + 逐个 copy 文件
```

### 46.5 确认闸与回收站：验下来是好的

| 契约 | 实测 |
|---|---|
| `write` 已存在无 `overwrite` | 拒绝，并提示 `overwrite=true`；覆盖时留 `.bak-时间戳` ✓ |
| `replace` 默认 | **dry-run，不落盘**；要落盘必须 `dry_run=false` **且** `confirm=true`，缺一个都不写 ✓ |
| `delete` 无 `confirm` | 拒绝，文件不动 ✓ |
| `delete` 带 `confirm` | 删除并**进回收站**（`data/trash/<时间戳>-<名>`）✓ |
| `move` | 目标不存在才成功，**源进回收站**；目标已存在则拒绝且源不动 ✓ |
| `copy` 目标已存在 | 拒绝；`overwrite=true` 才覆盖且先备份 ✓ |
| `zip` | 生成合法包，目录打包内容正确 ✓ |
| `compare` | 相同报 0 行差异、不同能报出差异行 ✓ |

（第一版探针里我以为 `delete` 带 `confirm` 也删不掉——是我探针漏传了参数，不是工具缺陷。
这条记下来是因为**"先用最小用例复现再下结论"**比相信一次输出更省事。）

### 46.6 判据：字节级对账

11 项检查里，最有牙的是这几条：

- **write 逐字节保真**：LF / CRLF / 无尾换行 / 中文 四种输入，写盘字节必须与原串编码完全相同；
- **append 只在末尾追加**：6 种换行组合，`新字节 == 旧字节 + 追加串编码`；
- **连续 5 次追加不累积**：显式检查不出现 `\r\r\n`；
- **GBK 追加后仍是 GBK**：用 `decode("gbk")` 成功 + 内容包含追加串；
- **确认闸**：`delete` 无 confirm 文件必须还在、带 confirm 必须消失且回收站新增副本；
- **replace 双条件**：默认不落盘、缺 confirm 不落盘、两者齐备才写。

`tests/test_file_verify.py` **15 条**：12 项单点 + 全项通过 + **3 条"判据有牙"**
（恢复 newline 翻译、把 GBK 转成 UTF-8、去掉 delete 确认闸，判据都必须报错）。

### 46.7 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_file.py` | 11 项（字节保真 / 编码保留 / 确认闸 / 回收站 / 打包比较 / 检索） |
| `scripts/acceptance_v02.py` | 新增 `file` 项并进 `hard_names`；`step_total` 26 → 27 |

### 46.8 诚实边界

- 只验**文件级**语义：`tree` 深度限制、`list` 排序与分页只做了冒烟；目录级 copy/move 明确不支持
  （只验了"拒绝 + 给替代方案"）。
- **`_write_utf8` 改成不做换行转换后，Windows 下 `write` 产出的就是 LF**（此前是 CRLF）。
  这让"写什么是什么"成立，但依赖 CRLF 的外部工具（老 `.bat`、部分 Windows 编辑器配置）可能需要注意。
- 编码检测依赖 `read_text` 的启发式：UTF-16 / 带 BOM / GB18030 生僻字只做了 GBK 一例实测。
- 回收站是 `data/trash/` 下的平铺副本：没有索引、没有过期清理、`move` 之后的回收站副本与目标
  是两份独立文件（占双倍空间），长期会不会膨胀未验。
- 只验单文件、单目录量级；大文件（百 MB+）的分块读写与内存占用未验。

## 47. `text`：把两个量纲加起来说成「8 个词」（2026-11-24 第三十轮）

### 47.1 顺手先补完上一轮的尾巴

第 42 轮末尾发现 `round` 会把**同一事实渲染两遍**（目标句裁 60 字进「本轮」行，全文 200 字又进
「其它」桶，去重对不上）——不丢数据，但同一内容占两份预算，违背"压缩省 token"。

修法：`_rp_pick_goal` 额外返回**来源句**，据此判断"目标行是否已完整代表这句原文"：
- 原文 ≤ 60 字 → 由「本轮」行完整代表，桶里跳过它（不重复、不丢失）；
- 原文更长 → 不把目标塞进「本轮」行（该行只留「第 N 轮」），全文只在一个桶里出现一次。

判据新增"同一事实不重复渲染"+ 一条有牙变异（注入重复渲染必须被抓），已并入 §45 的门禁。

### 47.2 `text` 的两个缺陷：都是"输出误导"

`text`（11 个子命令）此前基本没有差分覆盖。它是**纯文本变换**，最适合逐字符对账。验下来
transform 本身几乎都对，错在**怎么报数**：

| 缺陷 | 实测 |
|---|---|
| **`stats` 把英文词与中文字加成一个数** | `'hello world / second line here / 第三行'` 报「8 个词」，实际 5 英文词 + 3 中文字——混合文本虚高 33% |
| **`extract` 的数字全是碎片** | `2026-11-24` 被拆出 `2026`/`11`/`24`，URL 里 `?b=1` 的 `1` 也算数字；一句普通文本"抽出"5 个数字、其中 4 个是别人的片段。而且「6 类」把 **0 命中的类**也算进去 |

修法：

| 修正 | 内容 |
|---|---|
| 结论不混量纲 | 混合文本说「5 英文词 + 3 中文字」；纯英文说「5 个词」；纯中文说「3 个中文字（无分词器，按字计）」 |
| 数字去碎片 | 先算 url/date 的字符区间，`number` 命中落在其中就跳过（`3.14`、`42` 留下，`2026`/`11`/`24`/`1` 剔除） |
| 命中类诚实 | 结论改为「N 项（4 类有结果 / 共查 6 类）；2 类没命中：ipv4、codeblock」，`data.hit_kinds` 一并给出 |

### 47.3 判据：能手算的一律手算

8 组检查，全部用"手算期望值"对账，不采信工具自己的说法：

| 检查 | 手算对账点 |
|---|---|
| `stats` | 字符 29/4/33、行 1/1/3、词数分档表述；**且明确禁止**出现「8 个词」这种相加结果 |
| `extract` | 日期片段/URL 里的数字**不许**出现；`3.14`、`42` **必须**出现；空类不许算命中 |
| `regex`/`replace` | 命中数 2；`count=1` → `baa`；反向引用 `(\w+) (\w+)` → `smith john` |
| `lines` | dedupe→`[a,b,c]`、sort→`[a,b,c]`、filter→`[a]`、number→`[1. b, 2. a]`、join→`[b a c]`；未知算子诚实失败 |
| `wrap`/`encode` | 宽度 10 逐行 ≤10；base64 `aGVsbG8=`、hex `4142`、url `a%20b%26c` 且三种都往返一致 |
| `template` | `{var}`/`$var`/`{{var}}` 三种都填；缺变量**必须失败**并点名 |
| `table` | CSV↔Markdown 往返，含逗号字段要加引号且内容不丢 |
| `diff` | 相同报「一致」；不同报差异行 |

`tests/test_text_verify.py` **12 条**：8 项单点 + 全项通过 + **3 条"判据有牙"**
（把量纲加回去、把碎片数字放回来、把缺变量改成静默成功，判据都必须报错）。

### 47.4 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_text.py` | 8 组已知答案对账 |
| `tests/test_text_verify.py` | 12 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `text` 项并进 `hard_names`；`step_total` 27 → 28 |
| `data/verify_context.py` | 新增"同一事实不重复渲染"+ 有牙变异 |

### 47.5 诚实边界

- 只验"结果对不对"，**不验算法完备性**：`regex` 用 Python `re` 语义、`wrap` 只在英文空格断词
  （中文无空格文本会整行不折），`extract` 的 `number` 只做"排除 url/date 区间"这一层去噪
  （科学计数法、千分位、负号、单位后缀都不识别）。
- `stats` 的"句"按标点切分，中文省略号/引号场景未验；`paragraphs` 只认空行分段。
- `table` 只验 2×2 小样本与逗号字段：转义引号（`""`）、多行字段、BOM、CRLF 表格都未验。
- `encode` 只验 base64/hex/url：unicode/html/csv 三种只做了存在性检查。
- `lines` 只验 5 个算子，`strip`/`truncate`/`merge` 这类未逐个对账（未知算子会诚实失败）。

## 48. `data`：求和求出一张空表，还告诉你成功（2026-11-24 第三十一轮）

### 48.1 起因

`data`（8 个子命令）此前只有 `convert` 有差分覆盖（第 32 轮做的 4×4 矩阵），其余
`query`/`csv`/`json`/`validate`/`schema`/`sqlite`/`yaml`/`toml` 基本没验。
它是数据任务主力，错起来是**静默算错**——比报错危险得多。

### 48.2 缺陷 1：`select` 写不存在的列 → 整列空白，仍报 ok

```
query rows=4 select="sum(amount)"
→ 结论：查询结果 4/4 行
  关键：sum(amount) / （每行都空白）
```

用户要"求和"，拿到一张空表还被告知成功。根因：`_apply_rows` 里
`{column: row.get(column, "") for column in columns}` —— 未知列静默变空串。

修法：区分"普通列"与"聚合列"，两者都校验存在性；未知就失败并列出可用列：

```
结论：select 列不存在：'sum(amount)'（可用：_count、_group、amount、dept、name）；
      要聚合写成 sum(字段)/avg(字段)/min/max/count()
```

### 48.3 缺陷 2：多字段分组 = 全部落进一个空标签桶

```
query rows=4 group="dept,name"
→ _group | _count
        | 4            ← 4 行被合成 1 组，标签是空串
```

根因：`group` 被当作**单个字段名**去 `row.get("dept,name")`，取不到 → `label=""`，
于是所有行进同一个桶。聚合结果彻底错，但看起来"有结果"。

修法：逗号（含中文逗号）切字段、逐个校验存在性、标签用 `|` 连接：

```
_group | _count
A|甲   | 1
B|乙   | 1
...
```

### 48.4 缺陷 3：`validate` 的行列只在正文，不在 data

非法 JSON 的「第 3 行第 1 列」只写在 `key` 行里，`data.line`/`data.column` 是 None——
读 `data` 的调用方拿不到坐标。修法：位置同时进 `data`（`valid=False, line, column`），
合法时也给 `valid=True, type, chars`。

### 48.5 顺手补齐：分组聚合

原来 `group` 只能数行数（`_count`），报表场景根本不够用。现在 `select` 支持
`sum(col)/avg(col)/min(col)/max(col)/count()`：

| 用法 | 结果（样本 A:100/50/300、B:250） |
|---|---|
| `group=dept&select=dept,sum(amount),avg(amount),count()` | A → 450 / 150 / 3；B → 250 / 250 / 1 |
| `select=sum(amount),avg(amount),min(amount),max(amount)`（不分组） | 一行：700 / 175 / 50 / 300 |
| `group=dept,name&select=name,sum(amount)` | 每组一行，分组列从 `_group` 拆回 |

细节：`int` 结果不带小数点（450 而不是 450.0），非数字值跳过（不参与 sum/avg），
无有效数字时聚合列给空串而不是 0（0 会是谎报）。

### 48.6 缺陷 4：YAML 多文档抛 PyYAML 原文

`a: 1\n---\nb: 2` → `YAML 解析失败：expected a single document in the stream`——
既没说这是**本工具只解析单文档**，也没给下一步。修法：常见错误翻译成可操作的话术
（单文档限制 / 缩进冒号引号检查），保留原文首行供排查。

### 48.7 判据：手算答案对账

| 检查 | 手算对账点 |
|---|---|
| `query` where/order/limit/select | `amount>100` → 乙/丁；`order desc+limit 2` → 丁/乙 |
| 分组聚合 | **A=450/150/3、B=250/250/1；整表 700/175/50/300** |
| 多字段分组 | 4 行 4 组、标签 `A|甲` 形式、无空标签；未知字段诚实失败 |
| 未知 select | 必须失败 + 列出可用列（不许空白冒充） |
| `json` | 路径 `users[1].n` → `b`；路径不存在/坏语法都诚实失败 |
| `validate` | 合法/非法判定；非法 JSON 行号 = 3（**在 data 里**） |
| `sqlite` 只读闸 | SELECT 可跑；DELETE/DROP/UPDATE/INSERT **四类全拒**；库内容不变 |
| `csv`/`schema` | where dept=A → 3 行；schema 3 字段 |
| `yaml`/`toml` | 正常解析；多文档失败要说清限制 |

`tests/test_data_verify.py` **13 条**：9 项单点 + 全项通过 + **3 条"判据有牙"**
（未知列填空白、多字段分组退化、只读闸失效——都必须被抓）。

### 48.8 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_data.py` | 9 项（含 sqlite 只读闸与库内容未变校验） |
| `tests/test_data_verify.py` | 13 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `data` 项并进 `hard_names`；`step_total` 28 → 29 |

### 48.9 诚实边界

- 聚合只覆盖 `sum/avg/min/max/count`：`count(distinct)`、`median`、加权平均、多级求和都没有；
  数字解析走 `float()`，所以千分位 `1,200`、百分比 `12%`、货币符号都不识别（会当非数字跳过）。
- `where` 只支持单条件（`字段 op 值`），**没有 AND / OR / in / like / 复合条件**——
  多条件要分两次调用或改用 `csv` 再过滤。
- `group` 之后 `order` 只能排聚合列，按原始列排序未验。
- `sqlite` 只验"写操作被拒 + 库未变"，没验 ATTACH / VACUUM / PRAGMA 写类语句、多语句注入、
  以及库文件在允许根之外的路径防护。
- `json` 的 jsonpath 是内置子集：过滤器（`[?(@.x>1)]`）、通配、递归下降都未验。
- `yaml`/`toml` 只验基本往返，锚点/多文档/日期类型的行为只做了"失败要说明"这一层。

## 49. `diagnose`：最常见的报错它一个都不认识（2026-11-24 第三十二轮）

### 49.1 为什么这个 action 优先级高

`diagnose` 此前 0 条差分用例，而它是排障闭环的**入口**：归因错了，模型就去修错的地方，
后面所有步骤都白做。

### 49.2 缺陷 1：常见 Python 运行时异常全都没规则

拿最典型的 8 种运行时错误去问，结果**全部「未分类 / 置信度 0.0 / 没有候选假设」**：

| 输入 | 修前 |
|---|---|
| `KeyError: 'timeout'` | 未分类，置信 0.0 |
| `IndexError: list index out of range` | 未分类 |
| `AttributeError: 'NoneType' object has no attribute 'strip'` | 未分类 |
| `TypeError: unsupported operand type(s)` | 未分类 |
| `ValueError: invalid literal for int()` | 未分类 |
| `ZeroDivisionError: division by zero` | 未分类 |
| `UnboundLocalError: local variable ... referenced before assignment` | 未分类 |
| `RecursionError: maximum recursion depth exceeded` | 未分类 |

原来的规则集只覆盖 import/compile/dependency/test/timeout/missing_file/entry/path/encoding/
planning —— **全是"项目级"故障，没有一条"代码运行时"故障**。而模型天天遇到后者。

修法：新增 10 条规则

| 新规则 | 类别 | 产出的假设（可执行） |
|---|---|---|
| `py.runtime.key_error` | runtime_error | 字典缺少键 `$key`（拼错/缺字段/用 `.get()`） |
| `py.runtime.index_error` | runtime_error | 序列下标越界（长度判断缺失/循环边界 off-by-one） |
| `py.runtime.attribute_error` | runtime_error | 对象没有该属性（类型不符/None 上取属性） |
| `py.runtime.type_error` | runtime_error | 类型不匹配（str 与数字混用/参数个数错） |
| `py.runtime.value_error` | runtime_error | 值不合法（输入格式/范围，需校验后重试） |
| `py.runtime.zero_division` | runtime_error | 除数为 0（分母空/全零，均值前没判空） |
| `py.runtime.unbound_local` | runtime_error | 局部变量赋值前引用（分支漏赋值/作用域写错） |
| `py.runtime.recursion` | runtime_error | 递归过深（缺终止条件/深链未改迭代） |
| `net.connection_error` | network_error | 连接失败（目标未启动/端口域名错/代理 DNS） |
| `net.timeout_error` | timeout | 超时（服务慢/阈值过小） |

修后同样输入：`KeyError: 'timeout'` → 类别 `runtime_error`、置信 **0.85**、
结论「字典/映射缺少键 timeout（键名拼错、数据缺字段，或用 .get() 兜底）」。

### 49.3 缺陷 2：结论行是 markdown 标题

```
结论：# 推理报告（模式：failure；结论类别：runtime_error）
```

模型要往下读第二行才知道根因。修法：结论 = **最可能的假设** + 类别 + 置信度：

```
结论：字典/映射缺少键 timeout（…）（类别 runtime_error，置信 0.85）
```

这里还踩了一个坑：`reasoning["hypotheses"][0]` 的字段名是 **`claim`**，我先写成
`text`/`hypothesis`，于是取值恒为空、静默回退成"没命中任何规则"——**看起来像规则没生效，
其实是读错键**。这类错误必须靠"断言结论里有 $key 变量替换后的内容"才抓得住。

### 49.4 缺陷 3：非报错文本也出一份 failure 报告

输入「今天天气不错，我去吃了碗面。」→ `ok=True`，结论是一份 `未分类/置信 0.0` 的推理报告，
不说"没识别到错误特征"。修法：没有候选假设时直接说人话，并给方向：

```
结论：没识别到已知错误特征（类别未分类，置信 0.00）：这段文本里没有可归因的报错行/异常类型
下一步：贴**完整 traceback**（含最后一行 XxxError: ...）或失败输出；只有正常日志时不必用 diagnose
```

### 49.5 判据：14 类报错 + 3 条诚实性

| 检查 | 内容 |
|---|---|
| 类别归因（14 类） | KeyError/IndexError/AttributeError/TypeError/ValueError/ZeroDivision/UnboundLocal/Recursion/ModuleNotFound/Syntax/FileNotFound/Connection/Timeout/pytest 失败——类别必须对、置信 > 0、**结论里点出关键线索**（如 `timeout`、`items`、`pandas`） |
| 结论可读性 | 不许以 `#` 开头、不许含「推理报告」、命中规则时不许说"没识别到" |
| 下一步可执行 | 命中时必须给探针（如 `python -c "import pandas"`）或「下一步」行 |
| 非报错诚实 | 普通叙述/正常日志：置信 ≤ 0.2、结论必须明说没识别到 |
| 空输入 | 诚实失败并提示传 traceback |
| 多层 traceback | 5 层调用栈也能归因到缺键 `items` |

`tests/test_diagnose_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（去掉运行时规则、结论退回 markdown 标题、非报错硬塞根因——都必须被抓）。

### 49.6 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_diagnose.py` | 6 组检查（14 类报错） |
| `tests/test_diagnose_verify.py` | 10 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `diagnose` 项并进 `hard_names`；`step_total` 29 → 30 |

### 49.7 诚实边界

- 规则是**正则匹配 + 加权后验**，不是真实语义理解：自定义异常类（`class MyError(Exception)`）、
  被包装过的错误（`raise RuntimeError("...") from exc`）、只给 `exit code 1` 而无文本，都识别不了。
- 只覆盖 Python 语法/运行时与少量网络错误：**shell/JS/Java/Go 的报错**基本靠通用兜底
  （"其他未归因原因"），没有语言特定的假设。
- 「其他未归因原因（证据不足…）」这条兜底假设会一直排在第二，posterior 13%~20%，
  看着像"两个候选原因"，其实只有一个真假设。
- 置信度是规则先验 × 权重的产物，**不是概率校准值**：0.85 不等于"85% 概率正确"。
- `next_probe` 只在规则登记了候选探针时才有内容（import/compile/部分依赖类有，
  运行时异常类没有）——运行时异常的下一步只能靠假设文本里的建议。

## 50. `reason` 决策：凭空气宣布"A 胜出，还很稳健"（2026-11-24 第三十三轮）

### 50.1 这个 action 错起来最危险

`reason`（mode=decision）是"选型/方案对比"的裁决器。它的错误方式不是报错，而是
**给出一个看起来很确定的错答案**——模型照着它选方案，后面全白做。

### 50.2 缺陷 1：零分数也宣布赢家，还标「稳健」

```
reason mode=decision options=["甲方案","乙方案"] criteria=["成本","风险"]
旧：决策结论：A（robust=True）
```

根因：`rank_options` 在**没有任何数值分数**时，加权和全 0、TOPSIS 全 0.5，
于是 `combined = 0.5×0 + 0.5×0.5 = 0.25` —— **所有选项同分**，它就按输入顺序
挑第一个当赢家，并把"没有反转风险"当成 robust。

修法：先检查选项里有没有数值分数；没有就**不调用 rank_options**（不给假赢家），
改走关键词启发式并**显式标注**：

```
决策初判（非引擎裁决）：甲方案 —— 关键词启发式，不是加权评分结果。
下一步：要确定性裁决：给每个选项补数值分数（options 里直接写 准则名: 数值）
```

置信度给 0.0、`robust` 保持 False，`decision.winner` 留空、只填 `heuristic_winner`。

### 50.3 缺陷 2：顶层 `scores` 被静默忽略

```json
{"mode":"decision","options":["A","B"],"scores":{"A":{"成本":9},"B":{"成本":4}}}
```
这是最直觉的写法，但引擎只认"分数写在 option 里"，旧实现**不报错也不生效**，
同样落进 50.2 的空转结论。

修法：`reason_bundle` 接收 `scores` 并合并进对应选项（`_as_text` 之后、进决策之前），
`tool_reason`/`_act_reason` 一路透传。

### 50.4 缺陷 3：只有 1 个选项也算"胜出"

```
options=[{"name":"A","cost":9}]  →  决策结论：A（robust=True）
```

那不是决策，是把唯一输入回显成裁决。修法：`len(options) < 2` 直接判
「决策无法判定：至少需要 2 个选项才能比较」，并说明怎么补。

### 50.5 同样的诚实化：无法判定 → ok=false

`_act_reason` 原来只要拿到 text 就 `ok=true`。现在决策模式下：
- 引擎赢家和关键词初判都没有 → **`ok=false`** + 给完整入参示例；
- 只有关键词初判 → `ok=true`，但结论里必须写明"关键词初判，非加权评分"。

### 50.6 判据：与手算加权对账

| 检查 | 手算对账点 |
|---|---|
| 加权排序 | 权重 0.7/0.3 → **A 胜**；翻转 0.3/0.7 → **B 胜**；对称 0.5/0.5 时差距 < 0.15 |
| 三分量 | `combined` 必须等于 `0.5×weighted_sum + 0.5×topsis`（逐项复算） |
| 零分数 | 不许有 `winner`；若有 `heuristic_winner`，正文必须含"初判/启发式"，且 `robust=False`、置信 ≤ 0.5 |
| 顶层 scores | 合并后 A 的 `raw_scores.cost` 必须 = 9.0 且 A 胜 |
| 选项不足 | 单选项不许给赢家 |
| 支配检测 | 全面劣的「差」必须列在 `dominated_by`，「好」不许被支配且必须胜出 |
| 稳健性 | `decision.robust` 必在，正文提"稳健/敏感" |

`tests/test_reason_verify.py` **11 条**：7 项单点 + 全项通过 + **3 条"判据有牙"**
（排名反转、零分数给假赢家、顶层 scores 被丢弃——都必须被抓）。

### 50.7 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_reason.py` | 7 组检查（含手算加权与组合公式复算） |
| `tests/test_reason_verify.py` | 11 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `reason` 项并进 `hard_names`；`step_total` 30 → 31 |

### 50.8 诚实边界

- `rank_options` 的评分模型是 **0.5×加权和 + 0.5×TOPSIS**：两个分量都做了 min-max 归一化，
  所以 `weighted_sum` **不是原始加权和**（A 的 cost=9/risk=2 在两个准则上分别是最好/最差，
  归一化后加权和是 0.7 而不是 6.9）。判据里对的是"方向"和"组合公式"，不是原始数值。
- 只支持 `max`/`min` 两种方向，且缺省全按 `max`（没有"成本越低越好"的自动推断）：
  要表达"越小越好"必须显式写 `criteria=[{"name":"成本","direction":"min"}]`。
- 敏感度只做"权重在 1.0 以内扰动是否翻盘"这一层，不是连续敏感度曲线。
- 关键词初判只看选项名里的词，**不含任何语义理解**：名字起得含糊就会乱排。
- 支配检测是严格支配（所有准则都不差且至少一个更好），不处理近似支配/帕累托前沿可视化。

## 51. `capability`：模型根本不知道 DAH 会 Office（2026-11-24 第三十四轮）

### 51.1 为什么这行信息比"多一个功能"更重要

`capability` 是模型判断"DAH 能不能干这事"的唯一依据。**自述残缺 = 模型直接放弃调用**：
它不会去翻 `dah_help`，只会认为"这东西不会做 Office"，然后自己手搓一堆 pwsh。

### 51.2 缺陷 1：只展开 6 个家族，砍掉的恰好是最值钱的 5 个

```
· file：…  · text：…  · data：…  · net：…  · sys：…  · time：…
· …另有 5 个家族（dah_help 看全部）
```

被省略的 5 个是 `doc`（Word/Excel/PPT/PDF）、`media`（图片/EXIF/主色）、`report`（报告/README）、
`store`（键值/队列/缓存）、`flow`（多步流水线）—— **全是"没有替代品"的家族**；而留下的
`file/text/data/net/sys/time` 是任何工具箱都有的基本盘。

根因：`capability_lines` 用 `list(self.specs.items())[:limit]` —— **按注册顺序**截断，
谁先注册谁留下，与"模型最需要知道什么"无关。而且 handler 把 `limit` 写死成 `6`，
预算调大（2000）也一样只看到 6 个。

### 51.3 缺陷 2：家族名行本身会被预算裁掉

加上"全量家族名"一行后仍不够：它原来排在两条很长的「可交付 / 不可交付」行**之后**，
`budget_tokens=300` 时整个消失——最重要的可发现性信息反而最先牺牲。

修法（两处一起）：

| 修正 | 内容 |
|---|---|
| 家族名全量常驻 | 新增一行 `全部 11 个家族：file/text/data/…/flow（用 dah_help query=<家族名>）`，**不受 limit 影响** |
| 排序按重要性 | `代码状态(fp)` → **家族全量** → 可交付/不可交付 → 家族细节 → 增强依赖 |
| limit 跟随预算 | `<900` 展开 6 个、`900~1600` 展开 9 个、`≥1600` 展开全部 11 个 |
| 裁剪说明改写 | 「另有 5 个家族」→「以上只展开了 N 个家族的细节；其余 M 个见上面那行家族名」 |

现在 `budget=300` 的输出：

```
· 代码状态：进程与磁盘一致 fp=1654004e0a93（115 个源文件）
· 全部 11 个家族：file/text/data/net/sys/time/media/doc/store/report/flow（…dah_help…）
· 可交付：…（12 类）
  …（另有 12 行关键信息已省略）
```

### 51.4 自述反过来也要可核对：stdlib 生成是真的

`capability` 声称"未装 openpyxl/python-docx，**走内置纯 stdlib 实现**"。这句如果不真，
就是过度承诺。判据实测（本机确实没装 openpyxl/python-docx）：

| 验证 | 结果 |
|---|---|
| `doc write-xlsx` 产出 | 1.7 KB，zip 成员齐全（`[Content_Types].xml`/`xl/workbook.xml`/`xl/worksheets/sheet1.xml`） |
| 单元格内容 | 中文「甲/乙」与数字「3/7」都在 sheet1.xml 里 |
| `doc write-docx` 产出 | 1.8 KB，`word/document.xml` 含标题与正文 |
| 自读回 | 两者都能被 `doc xlsx`/`doc docx` 正常读回 |

**结论：自述没有夸大**——这一条是"通过检查"，不是缺陷。

### 51.5 判据

| 检查 | 内容 |
|---|---|
| 家族全量可发现 | 4 档预算（300/600/1200/2400）下都必须能看到全部 11 个家族名，且 `doc/media/report/flow/store` 必须点名 |
| 细节随预算展开 | 400→2 行、2000→11 行；预算变大不许反而变少 |
| 代码状态在第一条 | 300 与 1600 两档都必须第一条是 `代码状态 … fp=…` |
| 自述数与真实一致 | 「全部 N 个家族」的 N 必须等于 `len(REGISTRY.handlers)`；`can_deliver`/`cannot_deliver` 都非空且结论数字对得上 |
| stdlib 声明为真 | 独立用 `zipfile` 解析产出的 xlsx/docx（不信 `doc` 自己的说法） |
| 裁剪有说明 | 密集裁剪时必须出现「只展开/其余/省略/另有」之一 |

`tests/test_capability_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（去掉家族名行、自述家族数写成 99、write-xlsx 报 ok 不产文件——都必须被抓）。

打牙齿踩的坑（第 4 次同类）：`SpecRegistry` 类名不存在；`toolgroup.HANDLERS` 改了对
kit 家族**不生效**——真实分派表是 `kit.REGISTRY.handlers`，`capability_lines` 要打
`dah.kit.capability_lines`（模块级薄封装）。

### 51.6 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_capability.py` | 6 组检查（含 4 档预算 × 家族可发现、独立 zip 校验） |
| `tests/test_capability_verify.py` | 10 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `capability` 项并进 `hard_names`；`step_total` 31 → 32 |

### 51.7 诚实边界

- 家族**细节行**仍受 limit 裁剪：`budget=300` 时只能看到家族名，看不到某家族的子命令缩写
  （要细节必须 `dah_help query=<家族名>`）——这是预算与信息量的取舍，不是缺陷，但占用一次调用。
- `can_deliver`/`cannot_deliver` 是**静态文案**（12/6 条），不随本机环境变化：没装 openpyxl 时
  它仍写"Office 可交付"（因为走 stdlib 实现，实测成立）；但若某天真出现"声明可交付、实际做不到"，
  现有判据只覆盖 Office 这一类，其它家族不验。
- 只验"自述与注册表/依赖一致"，**不验能力实现质量**（能生成 xlsx ≠ 生成的 xlsx 在 Excel 里
  打开无警告）。
- fp（代码指纹）只说明"进程与磁盘一致"，**不说明磁盘代码是否正确**——它是漂移检测，不是正确性证明。

## 52. `spec`：一句"帮我做个系统"就换到一份"已冻结"的规格（2026-11-24 第三十五轮）

### 52.1 为什么这个缺陷比"功能缺失"更危险

`spec` 是模糊需求的入口。它不报错，而是**给出一份 status=frozen 的规格**——下游 `deliver`
会把它当契约执行，照着交付垃圾还自称"符合契约"。整个项目的方向从第一步就错了。

### 52.2 缺陷 1：空话被冻成空壳规格

```
spec text="帮我做个系统"
旧：规格 ：status=frozen，校验问题 0 条
```

打开 SPEC.md，每一条都是同义反复：

| 段 | 内容 |
|---|---|
| 目标 | 做个系统 |
| 预期结果 | 完成目标：做个系统 |
| 硬约束 | 按目标描述实现，不引入未声明的外部依赖 |
| 成功标准 | 交付物符合目标描述且可运行 |
| 范围 | 完成目标中描述的全部功能 |

而 `intent` 明明已经判定 `clear=False`、置信 0.90，并列出 4 个缺失维度
（io/success/environment/constraints）—— **`spec` 完全没接这道门控**。

修法：冻结前先跑 intent 门控：

| 条件 | 行为 |
|---|---|
| `clear=False` 且没给 `answers` | **拒绝冻结**，`ok=false`，回澄清问题 + 缺失维度 + 补答案写法，**不写文件** |
| `clear=False` 但给了 `answers` | 允许冻结（用户已回答） |
| `clear=True` | 直接冻结 |

修后：
```
结论：需求还不够明确（clear=False，置信 0.90），不冻结规格：先补答案
关键：· 怎样算完成？请给出可验证的成功标准…
证据：缺失维度：constraints、success、io、environment
下一步：把答案写进 params.answers（如 ["success=pytest 全绿","io=读 data.csv 输出 JSON"]）再调 sub=spec
```

### 52.3 缺陷 2：`io` 答案被静默丢弃

给了 `answers=["io=读 data.csv…"]`，答案**只记在 metadata 里**，正文的「范围」仍是
「完成目标中描述的全部功能」。根因：`_answer_target` 里没有 io/输入输出 的映射，
`_apply_answers` 也没有对应分支。

修法：补映射（`io`/`input`/`output`/`输入输出`/`输入`/`输出` → `io`）+ 补分支
（io → 范围 + 验收标准）。

### 52.4 缺陷 3：`expected_result` 目标无分支

`_answer_target` 会返回 `expected_result`，但 `_apply_answers` 的 elif 链里**没有这一支**，
于是 `expected=...` 的答案被彻底吞掉（同类静默丢弃）。修法：补分支（→ 成功标准 + 验收标准）。

### 52.5 缺陷 4：同义反复冒充条款

两处 fallback 默认值本身就是空话：

| 位置 | 旧默认值 | 新默认值 |
|---|---|---|
| `_fallback_success` | 交付物符合目标描述且可运行 | **未明确：需补充可验证的成功标准（如命令退出码 0 / pytest 全绿 / 输出格式）** |
| `_fallback_scope` | 完成目标中描述的全部功能 | **未明确：需补充交付文件 / CLI 命令 / 输入输出形态** |

「未明确」是**可被下游检测的缺口标记**，比一句听着像条款的空话诚实得多。

### 52.6 判据：只看可见正文（这轮踩的坑）

第一版判据搜整个文件，于是「io 答案被丢弃」抓不住——因为 `<!-- dah-spec: {...} -->`
元数据里存着原始 answers（含 io 的 `data.csv`），**正文里没有、元数据里却有**。

修法：`_visible()` 剥掉 `<!-- ... -->` 再查内容；`status=frozen` 这类状态**单独查元数据**。

| 检查 | 内容 |
|---|---|
| 模糊拒绝 | 必须 `ok=false`、**不落盘**、说清"需求不明确"、给缺失维度、给 `answers` 写法 |
| 明确冻结 | `status=frozen`（元数据）+ 正文含需求要点（data.csv/JSON）+ **无同义反复** |
| answers 落地 | 四类答案答案都必须在**可见正文**里出现（io→data.csv、success→退出码 0、environment→Python 3.12、constraints→第三方依赖） |
| expected 不丢 | `expected=输出 3 行 JSON` 必须进成功标准 |
| 空输入 | 不许同义反复，必须出现「未明确」标记 |
| intent 门控 | 模糊判 clear=False 且缺失维度 ≥2、问题 ≥2；明确判 clear=True 且置信度更高 |

`tests/test_spec_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（去掉门控、丢掉 io 分支、恢复同义反复默认值——都必须被抓）。

顺手被漂移审计抓到一个真问题：门控读了 `params["context"]`，于是 `spec.clarify`/`spec.plan`
必须声明 `context`（已补），`docs/DAH_DISPATCH.md` 已重新生成。

### 52.7 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_spec.py` | 6 组检查（含"只查可见正文"） |
| `tests/test_spec_verify.py` | 10 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `spec_gate` 项并进 `hard_names`；`step_total` 32 → 33 |

### 52.8 诚实边界

- 门控只判"需求文本够不够明确"（关键词/维度覆盖），**不理解需求本身**：写得很长但都是废话
  的文本可能拿 `clear=True`。
- `answers` 是 `key=value` 字符串列表，**不做语义校验**：写 `success=随便` 也会被接受。
- 修好的是"空话不许冻结"，**不是"规格一定正确"**：`clear=True` 的规格仍可能遗漏关键约束，
  人工/下游 `deliver` 门禁才是最后一道。
- 同义反复只清了这两处 fallback；其它段落（命令行固定示例 `python main.py --help`）仍是默认值。
- 判据只验本仓库自己的 spec 模块与工具层，**不验 `deliver` 拿到规格后是否真的照做**。

## 53. `report`：报告结构全对，每节标题都是「第 N 节」（2026-11-24 第三十六轮）

### 53.1 缺陷：小节标题被静默丢弃

```
report title="月度报告" sections=[{"heading":"摘要","text":"本月整体正常。"}, …]
旧：## 1. 第 1 节 / ## 2. 第 2 节 / ## 3. 第 3 节
```

根因：实现只读 `section.get("title")`，而**参数声明与调用示例用的是 `heading`** ——
字段名对不上，取不到就回退到 `f"第 {index} 节"`。于是报告**结构完全正确**（标题层级、表格、
段落都在），**每节标题却是无意义编号**：交付出去读者读不懂，交付者还以为完工了。

这类缺陷最阴：不报错、不缺字段、Markdown 渲染也看不出异常。

修法：`title` / `heading` / `name` 三个键都认（第 49 轮）：

```
report title="月度报告" sections=[{"heading":"摘要",…},{"title":"数据",…},…]
新：## 1. 摘要 / ## 2. 数据 / ## 3. 结论
```

### 53.2 顺手验了其它五个子命令（都通过，已并入判据防回归）

| 子命令 | 实测结论 |
|---|---|
| `table` | 竖线 `a\|b` 正确转义成 `a\\|b`；单元格内换行压成空格（GFM 不支持单元格换行，压平是对的）；不传 `columns` 能从 `rows` 推断表头；空 `rows` / 缺 `rows` **诚实失败** |
| `render` | 缺变量**诚实失败并点名**（「模板缺 1 个变量：missing」+ 已提供哪些 + `loose=true` 可放行） |
| `readme` | 是**可检测骨架**（`# 依赖安装命令` 这类占位），`name`/`usage`/`tree` 都生效 |
| `changelog` | **按 Keep a Changelog 约定顺序重排**（输入 fixed/added/changed → 输出 Added/Changed/Fixed）；支持中文类型（新增/修复原样保留）；无 `version` 给 `Unreleased` |
| `outline` | 标题原样保留，内容用「（待填）」占位（可被下游检测） |

### 53.3 判据

| 检查 | 对账点 |
|---|---|
| 小节标题 | `heading` 与 `title` 两种写法都必须出现在正文；**不许出现「第 N 节」**；一级标题必在 |
| 表格转义 | `a\|b` 必须变成 `a\\|b`；逐行统计分隔符数量（转义的不算）必须与表头一致；换行内容不许丢 |
| 表头推断 | 不传 `columns` 时出现 `\| a \| b \|`；空/缺 `rows` 必须失败 |
| 缺变量 | 必须失败 + 点名 `missing`；变量齐全时必须成功且正文是「你好 张三」 |
| 骨架标记 | README 必须有 `## 安装`/`## 用法`、含 name/usage/tree，**且看得出是骨架**（占位或注释式命令） |
| 分组顺序 | Added→Changed→Fixed 位置必须递增；条目不许丢；无版本给 `Unreleased` |
| 大纲占位 | 一级标题 + 每个 `## heading` 都在，且含「（待填）/TODO」 |

`tests/test_report_verify.py` **11 条**：7 项单点 + 全项通过 + **3 条"判据有牙"**
（去掉 heading 支持、去掉竖线转义、打乱分组顺序——都必须被抓）。

### 53.4 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_report.py` | 7 组检查 |
| `tests/test_report_verify.py` | 11 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `report` 项并进 `hard_names`；`step_total` 33 → 34 |

### 53.5 诚实边界

- `report` 只**组装**，不生成内容：`body` 空就是空，不会替你写摘要。
- `table` 的转义只处理 `|`：表格里的 `<`、`>`、`&`（HTML 实体）以及反引号未处理，
  在部分渲染器里可能仍有问题。
- 单元格换行被**静默压成空格**（未提示）——GFM 确实不支持单元格换行，但内容形态变了
  调用方看不出来。
- `changelog` 只认 Keep a Changelog 的 6 类（Added/Changed/Deprecated/Removed/Fixed/Security）；
  自定义类型（如「优化」）会原样成组、不参与约定重排。
- `readme` 的 tree 是**原样文本**，不做目录扫描：传错就是错，不校验路径是否存在。
- 判据验的是"Markdown 结构对不对"，**不验渲染效果**（没跑真实 Markdown 渲染器）。

## 54. `bridge`：sidecar 状态逐条读了个空（2026-11-24 第三十七轮）

### 54.1 缺陷 1：结构化状态恒空，全靠 summary 被"截"出来

```
bridge
旧：结论：本地 sidecar 状态: - slm: 可用 - guard: 可用 - pc: 可用
    关键：（空）
```

根因：`tool_bridge_status` 返回的键是 **`bridge`**，而 `_act_bridge` 只读
`result.get("servers") or result.get("entries")` —— **两把钥匙都不存在**，于是
`servers = []`，key 行永远是空的。

三个 sidecar 之所以还能看见，纯粹因为 `summary` 里也有同样文本、被
`_clip(summary, 200)` 带进了结论行。**这是脆弱的巧合**：`budget_tokens` 一紧、
或 summary 变长被截断，后面的 sidecar 就静默消失，模型会以为只有前面那几个存在。

修法：三个键都认（`bridge` / `servers` / `entries`），并在真拿不到列表时明说
「没有可用的 sidecar 状态条目（bridge 层未返回列表）」，而不是静默给空。

### 54.2 缺陷 2：「可用」到底是什么意思

文件级判断（`_cheap_bridge_entries`）只证明**模块可导入**（`detail: module=guard_server.server`），
不代表服务真能拉起。旧输出直接说「可用」，模型会以为 sidecar 已经在跑。

修法：

| 场景 | 输出 |
|---|---|
| 文件级（默认） | `slm: 可用（未拉起验证）` —— 明确告诉模型这不是"已验证能跑" |
| `probe=true` | `guard: 可用（7 工具）`，真实拉起并报工具数 |
| 拿不到列表 | `没有可用的 sidecar 状态条目（bridge 层未返回列表）` |
| 不可用 | `pc: 缺失`（措辞与 summary 的「缺失」统一，不再混用「不可用」） |

### 54.3 交叉验证：自述没有夸大

`probe=true` 真拉起三个 sidecar，全部成功：

| sidecar | 工具数 |
|---|---|
| guard | 7 |
| pc | 12 |
| slm | 35 |

与文件级「可用」一致 —— **这一条是通过检查，不是缺陷**。

### 54.4 判据

| 检查 | 内容 |
|---|---|
| 状态逐条落地 | 3 档预算（300/800/2000）下 key 行都必须列出 slm/guard/pc，且 `data.bridge` 里真有条目 |
| 可用性可验证 | `probe=true` 必须有 `running=true` 的条目、工具数 > 0、正文报出工具数 |
| 未验证要标注 | 文件级可用项必须出现「未拉起验证」 |
| 缺失诚实 | 模拟 pc 缺失（**同时**让 bridge 层抛错才走降级路径）→ data 里 `available=false`、正文「pc: 缺失」、**不许出现「pc: 可用」** |
| 判定来源 | `engine` 可识别（文件级 `dah.bridge` / `probe` / `fallback`），probe 时必须为 `probe` |

`tests/test_bridge_verify.py` **9 条**：5 项单点 + 全项通过 + **3 条"判据有牙"**
（清空 key 行、去掉「未拉起验证」、缺失一律说可用——都必须被抓）。

踩的坑：模拟"缺失"时只打 `_cheap_bridge_entries` **不生效**——因为
`bridge.bridge_status()` 成功时根本不走降级路径。必须同时让 bridge 层抛错。

### 54.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_bridge.py` | 5 组检查（含真拉起 probe） |
| `tests/test_bridge_verify.py` | 9 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `bridge` 项并进 `hard_names`；`step_total` 34 → 35 |

### 54.6 诚实边界

- 文件级"可用"只说明**模块可导入**，不代表依赖齐全、启动不报错：真拉起要 `probe=true`
  （耗时约 3 秒，本机实测）。
- probe 只统计**工具数**，不校验工具是否真能工作（能不能干活的证据在各自 sidecar 那边）。
- 判据里"模拟缺失"是**改内存补丁**，不是真的卸载 sidecar；真实的"注册了但启动崩溃"场景未覆盖。
- `engine=fallback` 说明 bridge 层异常，但**不告诉你是哪一类异常**（只记 `type(exc).__name__`）。
- 本机三个 sidecar 都可用，所以"不可用"分支只有模拟验证，没有真实反例。

## 55. `design`：要深色，给你一张亮色板（2026-11-24 第三十八轮）

### 55.1 缺陷 1：用户明确要的「深色」被静默忽略

```
design task="SaaS 数据看板"        → bg #F8FAFC（亮度 0.98）
design task="SaaS 数据看板 深色"   → bg #F8FAFC（亮度 0.98）   ← 完全一样
```

链路本身没坏：`wants_dark()` 对「SaaS 数据看板 深色」明确返回 **True**，色板打分也写了
`if dark: value += 6.0 if luminance < 0.35 else -2.0`。问题在于**打分被更强的项压掉**：

| 加分项 | 分数 |
|---|---|
| `Product Type` 精确匹配 | **+16.0** |
| 深色偏好（暗背景 +6 / 亮背景 −2） | 最多 +6，最差 −2 |

8 分的差距远小于 16 分，于是「深色」这条**用户明确要求**输给了"产品类型字符串匹配"。

修法：把深浅色从"加分项"改成**硬约束过滤**：

| 情况 | 行为 |
|---|---|
| `dark=True` | 先筛出亮度 < 0.35 的色板，只在子集里打分 |
| `dark=True` 但数据里没有深色板 | 退回全集，并记 `warning`（已标注） |
| `dark=False` | 先筛出亮度 ≥ 0.35 的色板 |

修后：`SaaS 数据看板` → `#F8FAFC`（0.98），`SaaS 数据看板 深色` → `#020617`（0.03）。

### 55.2 缺陷 2：垃圾输入也给出"确定建议"

```
design task="asdfghjkl qwerty"  → 风格 Minimalism & Swiss Style，毫无提示
```

实测最佳分数**恰好 0.0**（命中 0 个 token），而旧判据是 `best_score < 0` —— **漏掉了"恰好 0 分"**。
于是它把数据里第一条（No 最小）当推荐给出去。

修法三处：
1. 判据改 `best_score <= 0`（且用户没显式传 `style`）；
2. `recommend()` 把未命中写进 `warning`；
3. **`toolgroup` 层把 warning 提到第一条关键行** —— 原来 warning 只躺在 `data` 里，
   模型看到的正文和"确定建议"一模一样。

修后：
```
· ⚠ 注意：没有从查询里识别出产品类型/气质关键词，当前是数据里的默认风格，
  建议补充更具体的描述（如「SaaS 数据看板 深色」）
```

### 55.3 交叉验证：返回值没有编造

`design` 声称数据来自 DSH 插件离线库。用文件本身核对：

| 核对项 | 结果 |
|---|---|
| 4 组查询共 36 个色值 | **全部**存在于 1.5 MB `index.json` |
| 风格名（Data-Dense Dashboard / Minimalism & Swiss Style / Neumorphism） | 都在文件里 |
| 字体（Fira Code+Fira Sans / Lora+Raleway / Bodoni Moda+Jost） | 都在文件里 |
| `source` 路径 | 真实存在（1,496,553 字节） |

**这一条是通过检查，不是缺陷。**

### 55.4 判据

| 检查 | 内容 |
|---|---|
| 深色生效 | 3 组对比（浅/深成对）：色板必须不同，且深色亮度 < 0.35、浅色 ≥ 0.35 |
| 值可溯源 | 色值/风格名/字体逐个在 `index.json` 原文里查（大写比对），查不到即"编造" |
| 垃圾输入 | 必须出现「没有从查询里识别出」；正常输入**不许**误报 |
| 空输入 | 诚实失败并提示传 `task`/`query` |
| 四要素 | style/palette/fonts/layout 齐备，色板含 5 个键，且都出现在关键行 |
| platform | web/mobile/desktop 都被接受 |

`tests/test_design_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（深色被忽略、未命中警告被删、色值被编造——都必须被抓）。

### 55.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_design.py` | 6 组检查（含数据文件溯源） |
| `tests/test_design_verify.py` | 10 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `design` 项并进 `hard_names`；`step_total` 35 → 36 |

### 55.6 诚实边界

- 匹配是**关键词打分**，无语义理解：「beauty spa 疗愈」曾返回 `Spatial UI (VisionOS)`，
  换个说法结果就变；`豆腐`/`诗意`这类抽象气质基本靠 token 巧合。
- 深色判定只认 `dark/night/midnight` 等词（含中文映射），**「暗黑」「黑夜模式」「Dark」大小写**
  这类变体未逐一验证。
- `platform` 参数被接受但**当前不影响选型**（三档返回相同建议）——这是既有实现，未改。
- 溯源判据只证明"值出自数据文件"，**不证明它对这个查询是对的**（数据文件里有的色值都能通过）。
- 只验 `index.json` 存在时的路径；插件未安装时的内置回退（3 套调色板）只验了 `warning` 存在。
- 判据不验 `css_vars` 的 CSS 是否真能被浏览器接受（只数长度）。

## 56. `bigproject`：改名失败了，但没人知道为什么（2026-11-24 第三十九轮）

### 56.1 为什么这个 action 要单独验

`bigproject`（state/resume/impact/scale/rename）是长任务骨架，此前 0 条差分。其中
`rename` 是**会写盘**的工具——判断错误就会改坏无关文件，是全工具箱里风险最高的几个之一。

### 56.2 缺陷 1：真实失败原因被两层包装吞掉

```
bigproject sub=rename workspace=<项目> old=compute_total new=sum_amount apply=true
旧：结论：重命名 compute_total → sum_amount（已落盘）：0 个文件 / 0 处；ok=False
    关键：· 这是 dry-run 预览（未改文件）；params.apply=true 才落盘
```

模型看到的是「0 个文件 / 0 处」+「这是 dry-run 预览」——既以为工具坏了，又以为没执行。
真实原因在两跳之外：

| 层 | 内容 |
|---|---|
| `rename_symbol` 返回 | `error = "歧义拒做：旧符号还从其它模块被导入（疑似 re-export）：main.py -> pkg"` |
| `tools_bigproject` 包装 | **改写成泛泛的**「重命名未完成：old=compute_total 可能不存在或存在歧义」 |
| `_act_bigproject` 正文 | **完全不显示** error |

修法：
1. `tools_bigproject` 优先用 `rename_symbol` 的精确 `error`，另存 `error_precise`；
2. `_act_bigproject` 把失败原因作为**第一条关键行**（「失败原因：…」）。

修后：
```
· 失败原因：重命名未完成：歧义拒做：旧符号还从其它模块被导入（疑似 re-export）：use.py -> pkg
下一步：先消除歧义（处理 re-export / 统一导入路径）再重试；或改用更具体的限定名
```

### 56.3 缺陷 2：dry-run 提示是硬编码的

`key.append("这是 dry-run 预览（未改文件）；params.apply=true 才落盘")` —— 不管 `apply`
是真是假、有没有改动，都写这一句。于是 `apply=true` 已落盘时，正文还在说"未改文件"。

修法：按 `apply` 与实际结果动态生成：
- `apply=false` → 「这是 dry-run 预览（未改文件）；params.apply=true 才落盘」
- `apply=true` 且有改动 → 「已落盘 N 个文件」
- `apply=true` 但无改动 → 「未落盘（没有可改写的文件）」

### 56.4 缺陷 3：`next_` 一句走天下

`impact`、`state`、`resume`、`scale` 的「下一步」**全是同一句**
「改名前先 dry-run 看 journal；确认后 apply=true」，连 `scale` 参数非法也回这句。

修法：按 sub 给针对性建议（`impact`→改完跑测试、`state`→用 spec、`scale`→kind 取值…），
失败时按失败原因给（改名歧义 → 先消除 re-export 歧义）。

### 56.5 缺陷 4：失败却 `ok=true`

`_fail()` 只设 `is_error: True`，而 handler 用 `bool(result.get("ok", True))` ——
`ok` 键不存在 → 默认 `True`。于是 `scale` 传非法 kind 时正文写"失败"、状态却是 **ok**。

修法：`ok` 键不存在时回退看 `is_error`。

### 56.6 交叉验证：安全闸与落盘都是对的

| 场景 | 结果 |
|---|---|
| 有 re-export 歧义 + `apply=true` | `ok=false`，**文件零改动**，原因精确 |
| 无歧义 + dry-run | `ok=true`，报「2 个文件 / 4 处」，**文件未改** |
| 无歧义 + `apply=true` | `ok=true`，`pkg/core.py` 与 `use.py` 真的改了 |
| 改名正确性 | `def sum_amount` / `return sum_amount(items)` / `from pkg.core import sum_amount` |
| 残留检查 | 旧名 `compute_total` **0 处**残留 |
| `compile_ok` | **True**（改完代码仍能编译） |

**这几条是通过检查，不是缺陷**——安全闸会拒、预览真不写、落盘真改对。

### 56.7 判据

| 检查 | 内容 |
|---|---|
| 歧义安全闸 | `ok=false` + **逐文件字节比对零改动** + 正文含「歧义/re-export」 |
| 预览/落盘 | dry-run 前后文件内容完全相同；apply 后旧名 0 残留、新名 ≥4 处、`compile_ok != False`、**不许出现"未改文件"** |
| 失败原因可见 | 正文必须有「失败原因」行且带出 `rename.error` 前 20 字；不许出现泛化文案 |
| next 针对性 | 4 个 sub 的「下一步」至少 3 种不同；非 rename 的 next 不许提"改名" |
| 失败必须 fail | 非法 kind → `ok=false`；合法 kind → `ok=true` 且有任务数 |
| state/resume | 项目 id 与阶段必须一致 |

`tests/test_bigproject_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（dry-run 也写盘、原因被泛化、失败也报 ok——都必须被抓）。

### 56.8 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_bigproject.py` | 6 组检查（含逐文件字节比对、真实落盘并检查残留） |
| `tests/test_bigproject_verify.py` | 10 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `bigproject` 项并进 `hard_names`；`step_total` 36 → 37 |

### 56.9 诚实边界

- 只验 Python 的**模块级符号**改名：类方法、实例属性、字符串里的名字、`__all__`、
  动态 `getattr` 都不在覆盖内（歧义检测会拒做一部分，但不保证全）。
- 歧义检测是**保守策略**（宁可拒做）：`main.py -> pkg` 这种被判歧义时其实可能可以安全改，
  但工具选择不改——这是安全取舍，不是缺陷。
- `state`/`resume` 只验"两者一致 + 有 next_action"：**没验**里程碑推进后状态是否正确更新
  （那需要跑完整 deliver 流程，耗时数分钟）。
- `impact` 只验"给出受影响文件数"，**没验**这些文件是否真的受影响（无独立 oracle）。
- `scale` 只验 kind 合法性与任务数 > 0：**没验**规划质量（任务拆分是否合理、层级是否最优）。
- 判据在临时工作区上跑，**不碰真实项目**；但也因此没覆盖"真实项目里 `.dah/` 状态库已有内容"的场景。

## 57. `help`：查不到就给你倒 31 条（2026-11-24 第四十轮）

### 57.1 缺陷 1：无命中时把全部 action 倒出来

```
help query="jsno"    （json 的换位错拼）
help query="watch"   （根本不存在的词）
旧：DAH 工具组 31 个 action（筛=jsno，命中 31）
    · help（query?）— 查 action 目录与示例
    · deliver（task, …）— 一句话交付项目
    …共 31 行，2679 字符
```

既不告诉"没命中"，也不给候选，**直接把目录倒出来**。这是最直接的 token 浪费：
模型问一次答不上来的问题，就要读 2679 字符，还拿不到答案。

修法：无命中时按三级递降

| 顺序 | 行为 |
|---|---|
| 1 | `difflib` 在 **action 名**上找近似（`decod` → `decode`） |
| 2 | 在**子命令全名**（`data.json`）与**子命令短名**（`json`）上找近似 |
| 3 | 实在没有 → 明说「没有命中 X」+ 一行家族名 + 针对性下一步 |

关键细节：`jsno` 与 `json` 相似度 **0.75**，但与 `data.json` 只有 **0.46** ——
**只查带家族前缀的全名会漏掉短词错拼**，所以必须再查一遍短名池。

修后效果：

| query | 修前 | 修后 |
|---|---|---|
| `jsno` | 2679 字符 / 31 行 | **283 字符** → `data.json（…）` |
| `imedai` | 2679 字符 / 31 行 | **496 字符** → `media` 家族 |
| `watch` | 2679 字符 / 31 行 | **367 字符** → `flow.batch` 等 2 条近似 |
| `zzzzzz` | 2679 字符 / 31 行 | **369 字符** → 「没有命中」+ 19 个家族名一行 |

**省约 90% token，而且给了可继续查的线索。**

### 57.2 缺陷 2：口语别名查不到

```
help query="排障"
旧（修完 57.1 后）：没有命中 '排障'
```

但 `排障` **确实**在路由别名表里：`ALIASES["排障"] = "diagnose"`（`toolgroup.py:111`）。
help 的 haystack 只拼了 `action 名 + args + when + example + 子命令信息`，
**不含 `ALIASES` 与 `_KEYWORDS`** —— 于是模型用口语问就查不到。

修法：haystack 并入三张表（`ALIASES` / `_KEYWORDS` / `_KEYWORDS_EXTRA`）。

修后：`排障` → `diagnose`（319 字符）；`报错` → 命中 4 条；`代码` → `code`；
`配色` → `design`。

> 注：这个缺陷是在改完 57.1 之后**被既有测试抓出来的**（`query=排障` 应命中 diagnose）。
> 有意思的是那两个测试**之前是靠"全量兜底"蒙对的**——反正 31 条里一定有 `diagnose（`。
> 兜底一收，真实缺陷才暴露。

### 57.3 判据

| 检查 | 内容 |
|---|---|
| 参数名查询 | `limit`/`ns`/`sheet`/`cron` 都要定位到带该参数的子命令 |
| 子命令名查询 | `tree`/`exif`/`crop`/`glob` 定位到所属家族且带参数面 |
| 口语别名 | `排障`/`报错`/`代码`/`配色` 命中正确 action |
| 错拼候选 | `jsno`→`data.json`、`decod`→`decode`、`imedai`→`media`，且输出 < 700 字符 |
| 完全没命中 | 必须含「没有命中」+ 输出 < 700 字符 + 下一步提「家族」+ `data.miss=True` |
| 空 query | 必须给分组索引（11 组） |
| 家族名 | `doc`/`media`/`report` 列出全部子命令与参数面 |
| 预算 | 300 vs 2000 预算下都要能跑，低预算不许更长 |

`tests/test_help_verify.py` **12 条**：8 项单点 + 全项通过 + **3 条"判据有牙"**
（无命中倒全量、别名表清空、近似候选返回空——都必须被抓）。

踩的坑：判据最初用 `expected in text` 判近似候选，结果被 **log 路径末尾的 `.json`**
骗过（`…-help.json`），"没给候选"的情况判不出来。改成先剥掉 `log：` 行再比对。

### 57.4 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_help.py` | 8 组检查（含无效查询的字符数上限） |
| `tests/test_help_verify.py` | 12 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `help` 项并进 `hard_names`；`step_total` 37 → 38 |

### 57.5 诚实边界

- 匹配仍是**子串 + difflib 相似度**，无语义理解：同义表达（「机器环境」→`sys`）靠关键词表覆盖，
  表里没有的表达就查不到。
- 近似候选的 cutoff 是**经验值**（短名 0.7、全名 0.6）：太松会乱配（`watch` vs `patch` 0.6），
  太紧会漏（`jsno` vs `json` 0.75）。没有做系统的误配率评估。
- 判据的字符上限 700 是**经验阈值**：参考全量 2679 与本轮修后 283~370。查询命中多个家族时
  本来就会更长（如 `limit` 命 9 行、971 字符），那不属于"无效查询"。
- 只验 `action=help`（与 `dah_help` 等价的那条路径），**没验** MCP 层 `dah_help` 是否完全一致
  （另有 `test_dah_help_equals_help_action` 守这一条）。
- 别名表/关键词表是**人工维护**的，覆盖多少口语说法没有度量。

## 58. `flow`：变量根本没传过去，11 步都报 ok（2026-11-24 第四十一轮）

### 58.1 为什么这个 action 最该验

`flow` 是"省 token 的核心武器"：一条流水线一次调用跑完，**中间结果不进上下文**。
它错起来也最隐蔽——**每一步都报 ok，但下游拿到的是字面量字符串**。此前只有 2 条差分用例。

### 58.2 缺陷 1：按序号的变量引用完全失效（核心功能）

```
flow run steps=[
  {"action":"calc","params":{"expr":"6*7"}},                 → 6*7 = 42
  {"action":"calc","params":{"expr":"${1.data.value}+1"}}    → 计算失败：不认识的字符：'$'
]
```

两个原因叠加：

| 原因 | 说明 |
|---|---|
| `out` 缺省是空串 | `scope[step["out"]] = payload`，没写 `out` 就存进 `scope[""]`，`${1.…}` 取不到 |
| 正则不认数字开头 | `VAR_PATTERN` 头名要求 `[A-Za-z_]`，`${1.data.value}` **根本不匹配** |

而注释与示例恰恰都写 `${1.data.value}`。修前实测（`text stats` 那步）：

```
⚠ 第 2 步的 ${1.data.value} 没有来源（这一步之前导出的变量：（无））→ 已按字面量使用
→ 文本 15 字符 / 2 个词      ← 把 "${1.data.value}" 这 15 个字符当内容统计了
```

**注意 `ok=true`、结论写「2 步全部完成（失败 0 步）」** —— 一个完全空转的流水线看起来完美成功。

修法：
1. `out` 缺省 = **步骤序号字符串**（`"1"`、`"2"`…），与注释/示例一致；
2. `VAR_PATTERN` 头名允许数字开头（`[\w\-]`）。

修后同一用例：`42+1 = 43`，无警告。

### 58.3 缺陷 2：假警告（值传对了却报"没有来源"）

```
{"action":"calc","params":{"expr":"10*10"},"out":"base"},
{"action":"calc","params":{"expr":"${base.data.value}/2"}}
→ 100/2 = 50   ✓ 值对
⚠ 第 2 步的 ${{base.data.value}/2} 没有来源（…）→ 已按字面量使用，结果不可信   ✗ 假警告
```

根因在"整串就是一个变量"的快速判断：它只看「以 `$` 开头且无空格」，于是
`"${base.data.value}/2"` 被整个当成变量名（`name="{base.data.value}/2"`），`_lookup` 取不到
→ 记一条假 missing，**紧接着**第 170 行的正常 `VAR_PATTERN.sub` 又把值替换对了。

修法：整串判断改用**正则全匹配**（`^\$\{…\}$` 或 `^\$ident$`）。

### 58.4 缺陷 3：`continue_on_error=true` 时全失败也 ok=true

```
flow run continue_on_error=true steps=[读不存在1, 读不存在2]
旧：决策结论「2 步全部完成（失败 2 步）」+ ok=true
```

"不中断执行"被当成了"成功"。修法：有失败步骤 → `R.fail`，并在结论里列出失败步骤名：

```
结论：2 步全部完成（失败 2 步，0.00s）；失败步骤：file、file
下一步：看关键区里失败步骤的「末步下一步」，修参数后只重跑失败项
```

### 58.5 交叉验证（通过，不是缺陷）

| 场景 | 结果 |
|---|---|
| `${1.conclusion}` 传文案 | 第 2 步统计的确实是第 1 步结论 |
| `${base.data.value}/2`（显式 out + 后缀） | `100/2 = 50`，无假警告 |
| 真实写→读流水线 | 文件内容逐字一致（10 字符），第 2 步报出字符数 |
| 默认失败即停 | `stopped_at=1`，只执行 1 步 |
| 递归 flow / 14 步 / 空 steps | 三个守卫都诚实失败 |
| `plan` 只预演 | 零副作用（没写文件），提示改用 run |
| 引用不存在的字段 | 警告 + **可用键列表**（`ok、conclusion、key、evidence、next、data`） |

### 58.6 判据

| 检查 | 内容 |
|---|---|
| 按序号变量 | `${1.data.value}+1` 必须算出 **43**；结果里不许残留 `${`；不许有警告 |
| 显式 out + 后缀 | `100/2 = 50` 且**无假警告** |
| 真实流水线 | 写→读，文件内容逐字节一致 + 第 2 步报出字符数 |
| 失败语义 | 全失败/部分失败 → `ok=false` 且 `data.failed` 为 2/1；全成功 → `ok=true` |
| 失败即停 | 默认模式 `stopped_at=1` 且只执行 1 步 |
| 结构守卫 | 递归/超 12 步/空 steps 都必须诚实失败 |
| plan 零副作用 | 预演不许写文件 |
| 缺变量警告 | 必须警告且说到点子上 |

`tests/test_flow_verify.py` **12 条**：8 项单点 + 全项通过 + **3 条"判据有牙"**
（关掉变量替换、失败也报 ok、正则改回字母开头——都必须被抓）。

### 58.7 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_flow.py` | 8 组检查（含真实写→读与逐字节比对） |
| `tests/test_flow_verify.py` | 12 条（含 3 条有牙） |
| `tests/test_flow_warnings.py` | 2 条断言随"out 缺省=序号"更新（「此前导出」不再是「（无）」而是 `1`） |
| `scripts/acceptance_v02.py` | 新增 `flow` 项并进 `hard_names`；`step_total` 38 → 39 |

### 58.8 诚实边界

- 只验 Python 侧的值传递语义：**类型保留**（`${a.data.rows}` 整串时保留 list/dict）未单独验。
- `flow` 内部每步 `budget` 均分，**没验**某一步因预算不足被截断时下游拿到的是否完整。
- 只验"值传对/传错"，**不验**复杂流水线（嵌套字段、跨多步引用 `$3.a.$1.b`）的正确性。
- 步骤里只能调 DAH 自己的 action（不碰 shell）—— 这是设计边界，验了"递归被拒"，没验其它越权路径。
- 判据里"失败步骤也不许 ok"是**本轮的语义收紧**：如果某些调用方依赖"全部执行完就 ok"，
  行为变了（更诚实，但可能影响既有脚本）。

## 59. `calc`：一项都没算成，却报「合计 0」（2026-11-24 第四十二轮）

### 59.1 为什么这个 action 优先级高

用户纪律明确要求「数值/预算/占比/增速先调 `calc`，禁止心算」——它是所有数值结论的底座，
**算错了下游全错**。此前只有 7 条差分用例。

好消息：`calc` 本身质量**很高**，这轮主要是把已正确的行为钉住（防回归），只修到一处真缺陷。

### 59.2 缺陷：全部失败时报「合计 0」

```
calc exprs=["1/0", "1/0"]
旧：结论：批量计算 1 项，失败 1 项，合计 0
    关键：· 失败：1/0 → 除以 0
          · 合计 = 0                       ← 一项都没成功，这个 0 是假的
```

根因：`evaluate_many` 里 `total = Decimal(0)` 起手，全失败时它仍是 0，于是
`sum_display = "0"`。模型拿到「合计 0」会当成真实合计值——**把"没有结果"伪装成一个数**。

修法：
1. 统计 `succeeded`，无成功项时 `sum`/`sum_display` 都给 `None`；
2. 结论改「批量计算 N 项，**全部失败，没有合计值**」；
3. 关键行改「没有可加总的项（全部失败），不提供合计」；
4. 部分失败时补一句「合计 = 12（**3 项可加总**）」，说清只有几项参与合计。

修后：

| 场景 | 修前 | 修后 |
|---|---|---|
| 部分失败（1/0 混在 4 项里） | `合计 = 12` | `合计 = 12（3 项可加总）` |
| **全部失败** | `合计 0` + `sum: "0"` | `全部失败，没有合计值` + `sum: null` |

### 59.3 已验正确（本轮钉住）

| 行为 | 实测 | 说明 |
|---|---|---|
| `0.1+0.2` | **0.3** | 浮点会得 `0.30000000000000004` |
| `0.3-0.1` | **0.2** | 浮点会得 `0.19999999999999998` |
| `1.005*100` | **100.5** | 浮点会得 `100.49999999999999` |
| `2.675*100` | **267.5** | 浮点会得 `267.49999999999994` |
| `round(2.5)` | **3** | Python 内置 `round(2.5)` 是 **2**（银行家舍入） |
| `round(3.5)` | **4** | — |
| `round(0.125, 2)` | **0.13** | 浮点会得 0.12 |
| `round(2.675, 2)` | **2.68** | 浮点会得 2.67 |
| 显示 `1.05` `prec=2` | **1.1** | 显示层也是 HALF_UP |
| `12% * 300` / `300 * 12%` | **36** | 百分号位置无关 |
| `113/1.13*0.13`（增值税） | **13** | 财务实用场景 |
| 除零 / `1++` / `notafunc(3)` / `1e308*10` | 诚实失败 | 分别报「除以 0」/「表达式不完整」/「不支持函数」/「结果超出范围（1e-30…1e30）」 |
| 显示精度 | 默认 12 位有效数字 | `value` 字段**保留完整精度**（1/3 给 34 位） |

**`round()` 用 HALF_UP 而不是 Python 的银行家舍入，这点对财务场景很关键**——顺手确认了它是对的。

### 59.4 判据

| 检查 | 内容 |
|---|---|
| Decimal 精确 | 4 个浮点陷阱用例必须精确；且**不许与浮点结果相同**（用 `eval` 做反例对比） |
| 财务舍入 | `round(2.5)=3`、`round(0.125,2)=0.13`、显示层 `1.05→1.1` |
| 百分号 | `12% * 300` / `300 * 12%` / `12/100*300` 三种写法都得 36 |
| 错误诚实 | 4 类错误必须失败 + 原因对得上关键词 + 有下一步 |
| 合计语义 | 部分失败 `sum=12` 且 `summed=3` 且正文提"可加总"；**全失败 `sum is None`** 且正文不许出现「合计 0」 |
| labels | 甲/乙 必须替换表达式名，合计 60 |
| prec/显示 | `prec=2` → `0.33`；`value` ≥20 位；`display != value` |

`tests/test_calc_verify.py` **11 条**：7 项单点 + 全项通过 + **3 条"判据有牙"**
（换成浮点计算、round 退回银行家舍入、全失败又报 0——都必须被抓）。

### 59.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_calc.py` | 7 组检查（含用浮点做反例对比） |
| `tests/test_calc_verify.py` | 11 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `calc` 项并进 `hard_names`；`step_total` 39 → 40 |

### 59.6 诚实边界

- 支持 + − * / // % ** 与 `sqrt/round/min/max/sum/pi/e`：**三角函数、对数、阶乘、统计函数都没有**，
  真需要时得自己用 `**` 组合或换工具。
- 结果范围限制在 `1e-30 … 1e30`（超出明确报错），所以**天文学量级/微观量级算不了**。
- 显示默认 12 位有效数字（`value` 保留全精度）：**只看结论行会丢精度**，要紧的数字要读 `data.value`。
- 只验 `expr`/`exprs` 的算术语义：**没有**验括号嵌套极深、超长表达式（200 项）的边界行为。
- `round` 的 HALF_UP 是工具自己的选择（符合财务直觉），但**与 Python 语义不同**——
  依赖 Python 行为的下游代码要留意。

## 60. `think`：每个数字都标了来源，但两成路径根本取不到（2026-11-24 第四十三轮）

### 60.1 这个 action 的独特价值

用户在第 3 轮就问过「它有没有思考过程？能不能像正常 AI 一样输出出来？大声思考」。
`think` 的答案不是"我猜"，而是**确定性展开推理步骤**，而且每一步都标注数值来源字段：

```
假设 [h1] 字典/映射缺少键 timeout: 后验 0.852（hypotheses[0].posterior）；
  log-odds 1.750（log_odds）、先验 0.550（prior_log_odds）；支持 1 条（support）…
```

「标注来源」是它最值钱的设计，也是**最容易说谎的地方**——标注若是假的，模型就会相信一组编造的数字。

### 60.2 缺陷 1：证据行 `engine=None`

```
旧：证据：confidence=0.851953 engine=None
```

而 `data.engine` 明明是 `'dah.reason'`。根因：`_act_think` 的证据行写的是
`reasoning.get('engine')`，但 `engine` 在 **result 顶层**，`reasoning` 里没有这个键。
模型看到 `engine=None` 会以为"推理引擎没跑、这是兜底结果"。

修法：先取 `result.engine`，再回退 `reasoning.engine`；都取不到才写「（未标注）」。

### 60.3 缺陷 2：两成标注路径按字面取不到

写了一个"逐个解析标注路径"的判据，用 `a.b[0].c` 的形式去 `reasoning` 里取值，实测：

| 用例 | 标注数 | 解析失败 |
|---|---|---|
| KeyError | 19 | **10** |
| ModuleNotFound | 23 | **13** |
| Syntax | 23 | 13 |

失败的都是**短名**：

| 短名标注 | 实际位置 |
|---|---|
| `log_odds` / `prior_log_odds` / `support` / `contradict` / `rule_ids` | `hypotheses[i].*` |
| `target_category` / `expected_information_gain` / `discriminates` | `next_probe.*` |

字段本身**都存在**（不是编造），但读者/模型没有"当前基准对象"这个概念，按字面去
`reasoning.log_odds` 找就是找不到。

修法：标注一律给完整路径。修后 **84 处标注全部可解析，0 失败**。

### 60.4 交叉验证（通过，不是缺陷）

| 检查 | 结果 |
|---|---|
| 步骤数 | 4 类报错都展开 **6~8 步**，每步都有 title + detail |
| 数字与 reason 一致 | think 的首个后验 **0.852** == reason 的 **0.852** |
| 不编造 | 无证据文本（「今天天气不错」）不给假设、置信度 0、明确说"不编造原因" |
| 空输入 | 诚实失败并提示传什么 |
| 引导 | 报错文本会提示「可先 action=diagnose 再回来」 |

### 60.5 判据

| 检查 | 内容 |
|---|---|
| 步骤完整 | 4 类报错 ≥4 步、每步要有 title 与 detail |
| **标注可解析** | 括号里的每个 `a.b[0].c` 都必须能从 `reasoning`（或 result）解析出来 |
| 数字一致 | think 与 reason 的首个后验必须相同，且必须出现在正文里 |
| 引擎标注 | 证据行不许是 `engine=None`，必须出现 `dah.reason` |
| 空/无证据 | 空输入失败；无证据文本不许编假设、置信 ≤0.2、要说"不编造" |
| 引导 | 报错文本要提示改用 diagnose |

`tests/test_think_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（标注退回短名、证据行 engine=None、无证据硬塞假设——都必须被抓）。

踩的坑：`tool_think` 是用 `getattr(dah.reason, "reasoning_thoughts")` 从**包**上取函数，
所以补丁要打在 `dah.reason` 而不是 `dah.reason.explain`（打错地方 → 牙不咬，测试假通过）。

### 60.6 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_think.py` | 6 组检查（含 84 处标注路径解析） |
| `tests/test_think_verify.py` | 10 条（含 3 条有牙） |
| `dah/reason/explain.py` | 假设/探针的字段标注改成完整路径 |
| `dah/toolgroup.py` | 证据行 engine 取正确层级 |
| `scripts/acceptance_v02.py` | 新增 `think` 项并进 `hard_names`；`step_total` 40 → 41 |

### 60.7 诚实边界

- `think` 是**确定性展开**（规则前向链 + log-odds），不是 LLM 生发：**它的"思考"就是
  `dah.reason` 的推理轨迹**，遇到规则未覆盖的报错就只剩 1~3 步"未分类"。
- 判据只验"标注路径能解析 + 数字与 reason 一致"，**不验推理本身对不对**
  （规则是否合理、log-odds 权重是否恰当，属于 `dah.reason` 的设计问题，见 §49 的边界）。
- `workspace` 模式（读 `.dah/reason_L*.json` 里的历史记录）**未验**：需要真实项目工作区。
- 步骤上限是前 5 个假设、前若干条矛盾证据：**极复杂报错会被截断**（不会说谎，但会省略）。

## 61. `verify`：门禁没过，但一个字都不说为什么（2026-11-24 第四十四轮）

### 61.1 先说好消息：它不会骗人

`verify` 是交付前的**最后一道诚信门禁**——它说"通过"，模型就会宣布完成。所以最该验的是
**会不会把失败说成通过**。这轮测下来：**这条是守住的**。

| 场景 | ok |
|---|---|
| 空工作区（没项目） | `false` |
| 不存在的路径 | `false` |
| 项目在、门禁 `blocked` | `false` |
| 项目在、门禁 `failed` | `false` |
| guard 判 `passed` | `true`（反向也一致） |

### 61.2 缺陷全在"失败不可操作"这一侧

**缺陷 1：门禁跑不起来时不给原因**

```
# 手写 .dah/plan.json 但没走 guard 的 project_init
verify workspace=... milestone=1
旧：结论：工作区 …：未通过/未找到项目
    · 门禁 milestone: failed
    failed_checks = []      ← 空的
    detail = ""             ← 空的
```

真实原因藏在 `raw.error` 里：`project_gate: GuardError: 该工作区还没有项目` +
hint `先调用 project_init(...)`。**`summarize_gate` 只保留 status，把这些全丢了。**

**缺陷 2：`status=blocked` 时同样不给原因**

用真实 `GuardBridge.init()` 建了项目后再跑：

```
旧：· 门禁 milestone: blocked
    ← 然后就没有了
```

而 guard 实际返回：

```json
"reason": "项目还没有登记计划（project_plan），里程碑门禁无法确定验收层",
"next_action": "先调用 project_plan 提交任务 DAG"
```

**这两句是最有价值的可操作信息，一个都没进正文。** 模型只看到「blocked」，不知道要调 `project_plan`。

**缺陷 3：结论措辞误导**

项目明明找到了（`project_id` 都在、`status` 也查到了），结论却说「未通过/**未找到项目**」。

### 61.3 修法与效果

| 修法 | 位置 |
|---|---|
| `raw.error/hint/reason/next_action/extra_hint` 透到 `gate` | `mcp_server.tool_gate` |
| 关键行新增「未能执行 / 未通过原因 / 修复方向」 | `toolgroup._act_verify` |
| 结论按"没找到项目"与"门禁未通过"分开说 | 同上 |
| 「下一步」优先用 guard 的 `next_action` | 同上 |

修后同一场景：

```
结论：工作区 …：门禁未通过（blocked）——项目还没有登记计划（project_plan），里程碑门禁无法确定验收层
关键：
· 门禁 milestone: blocked
· 未通过原因：项目还没有登记计划（project_plan），里程碑门禁无法确定验收层
· 修复方向：先调用 project_plan 提交任务 DAG
下一步：先调用 project_plan 提交任务 DAG
```

模型可以照着直接做。

### 61.4 判据

| 检查 | 内容 |
|---|---|
| **绝不误报通过** | 空工作区/不存在路径/门禁 blocked/failed 都必须 `ok=false`；guard 判 passed 时必须 `ok=true` |
| 失败要解释 | 门禁失败必须有「未通过原因」或「未能执行」+「修复方向」；guard 给了 `reason`/`next_action` 就必须进关键行；「下一步」不能为空 |
| 结论措辞 | 项目找到了就不许说「未找到项目」；结论要体现门禁状态 |
| 参数校验 | 缺 `workspace` 必须诚实失败并提示 |
| 双向一致 | `verify` 的 ok 必须与 guard 的 status 一致（不许永远失败） |

`tests/test_verify_action_verify.py` **9 条**：5 项单点 + 全项通过 + **3 条"判据有牙"**
（一律报通过、把 reason 藏起来、结论退回误导文案——都必须被抓）。

### 61.5 门禁

| 位置 | 内容 |
|---|---|
| `data/verify_verify.py` | 5 组检查（真跑 `GuardBridge.init` + `guard.gate`） |
| `tests/test_verify_action_verify.py` | 9 条（含 3 条有牙） |
| `dah/mcp_server.py` | `tool_gate` 透出 error/hint/reason/next_action/extra_hint |
| `dah/toolgroup.py` | `_act_verify` 关键行 + 结论措辞 + 下一步 |
| `scripts/acceptance_v02.py` | 新增 `verify_gate` 项并进 `hard_names`；`step_total` 41 → 42 |

### 61.6 诚实边界

- **guard sidecar 必须可用**才能测门禁真实路径；sidecar 不可用时 `_fallback_init` 会兜底，
  判据里对 guard 不可用的分支是 skip 而不是 pass（不假装验过）。
- 判据只验"失败要说清原因"与"不误报"，**没验**门禁本身的检查项是否合理
  （编译/import/pytest/入口/契约各查什么，属于 guard 的设计）。
- `cleanroom` 门禁**未验**（要干净 venv 安装依赖，耗时数分钟）。
- 门禁是**长任务**（1~3 分钟）：验收里这条用了 420s 超时，仍可能因机器负载抖动。
- `status.json`/`state.json` 里 `phase=? status=?` 是这个最小测试项目没登记阶段导致的
  （诚实显示未知），不是缺陷。

## 62. `research`：问 GIL，前四条来源是两个 Python 脚本（2026-11-24 第四十五轮）

### 62.1 用户抱怨的地方终于定位到了

用户两次说过搜索质量不行（第 17 轮「效率和质量都比较低」、第 33 轮「不够顶尖」）。
这轮抓到最刺眼的一处：

```
research queries=["Python GIL 是什么"]
旧排序：
  [R1] C · 工具边界与 UI 形态讨论        — <old-slm-workstation>\docs\discussion\C-tools-ux.md
  [R2] workstation-r45-failinject        — ...\audits\evidence\r45\...yaml
  [R3] docmap                            — <slm2-root>\sidecar\slm_tools\docmap.py
  [R4] 反思可观测性设计                   — ...\REFLECTION_OBSERVABILITY.md
  [S1] Python 3.15.2 documentation       — https://docs.python.org/zh-cn/   ← 权威文档被挤到第 5
```

**根因不是搜索引擎，是本地 RAG 证据的准入策略。**

| 环节 | 原行为 |
|---|---|
| 收集 | `evidence[:8]` **无条件全收**，不看相关性 |
| 排序 | 本地证据 `trust="T0"`、网页 `trust="T3"`；按信任分级 T0 优先 → 本地永远排前面 |
| 后果 | 语料库里**任何**文件都能冒充"最高信任级证据"，把权威网页挤下去 |

`rag_agent` 只要语料库里有东西就会返回若干条，所以问 GIL 也能拿到 `docmap.py`。

### 62.2 修法：两道关卡 + 诚实交代

**关卡 1：相关性门槛**（命中个数 + 覆盖率都要达标）

```
_is_relevant(查询, 文档) = 命中词元数 >= 2 且 命中数/查询词元数 >= 0.2
```

**关卡 2：滤中文虚词**

第一版只加比例门槛（0.15），**完全没用**：查询「Python GIL 是什么」切出的单元是
`{python, gil, 是什, 什么}` —— 一篇无关文档只要提到 `python` 就得到 1/4 = 0.25，过了门槛。
所以必须先把虚词滤掉：

| 阶段 | 查询单元 |
|---|---|
| 滤前 | `{python, gil, 是什, 什么}` |
| 滤后 | `{python, gil}` |

滤后实测：3 篇无关文档 `overlap=0.00 / hits=0`，相关文档 `1.00 / hits=2` —— 干净分开。

**关卡 3：丢弃要交代**

```
缺口：本地 RAG 返回 4 条与问题词面不重叠的证据已丢弃（门槛：命中≥2 个查询词元且覆盖率≥20%）：本地语料可能没有相关内容
缺口：本地语料里没有与问题相关的证据（全部被相关性门槛过滤）：需要联网或补充入库
```

### 62.3 效果

| | 修前 | 修后 |
|---|---|---|
| 第 1 条来源 | `C-tools-ux.md`（无关） | **`docs.python.org`** |
| 本地无关证据 | 4 条，占前 4 | **0 条**（被丢弃并说明） |
| 来源总数 | 20 | 16（少的是噪音） |
| 事实数 | 10 | 6（少的是从无关文档抽的） |

### 62.4 判据

| 检查 | 内容 |
|---|---|
| 无关要丢 | 3 篇真实踩到的无关文档都必须被门槛挡住 |
| 相关要留 | 相关文档不能被误杀（门槛不能过严） |
| 虚词要滤 | 查询单元里不许出现 `是什`/`什么`/`the`/`is`；内容词 `gil`/`python` 必须在 |
| 丢弃要报 | 无关证据不许进 `sources`，且 gaps 必须含"不重叠"或"没有与问题相关" |
| 空输入 | 诚实失败并提示传 `queries`/`task` |
| 排序不能坏 | 随机博客不许排到 `docs.python.org` 前面（本轮只改本地准入，不动网页排序） |
| 单源要标 | 只有一个独立域名时必须提示"需标注未验证" |

`tests/test_research_verify.py` **11 条**：7 项单点 + 全项通过 + **3 条"判据有牙"**
（关掉门槛、清空虚词表、静默丢弃——都必须被抓）。

### 62.5 顺带修的既有测试

`test_research_use_rag_offline` 原来用「q1」配「本地知识：门禁通过才允许交付。」这种
**零词面重叠**的组合，正是新门槛要拦的情况。改成「Python GIL 是什么」配 GIL 说明，
保留原意（RAG 开启时本地证据要进 sources/findings）；另加
`test_research_drops_irrelevant_local_evidence` 专验无关证据被丢弃。

### 62.6 门禁

| 位置 | 内容 |
|---|---|
| `dah/bridge/web.py` | `_query_units`（含虚词过滤）、`_relevance_overlap`、`_is_relevant`；本地证据准入 + gaps 交代 |
| `data/verify_research.py` | 7 组检查 |
| `tests/test_research_verify.py` | 11 条（含 3 条有牙） |
| `tests/test_bridge_wrappers.py` | 修正 1 条 + 新增 1 条 |
| `scripts/acceptance_v02.py` | 新增 `research` 项并进 `hard_names`；`step_total` 42 → 43 |

### 62.7 诚实边界

- 相关性是**词面重叠**（英文词 + 中文 2-gram），不是语义匹配：同义表达（问「线程锁」
  而文档写「GIL」）会被判为不相关。这是为了确定性、零依赖、零 API 成本做的取舍。
- 门槛（≥2 词元、≥20%）是**实测选出来的经验值**（无关 0、相关 1.0），没有做系统的
  准确率/召回率评估；不同领域可能需要调。
- 只解决了"本地无关证据抢占前排"这一个问题。**网页之间的排序仍是 `authority_score`
  + 搜索位置**，没有语义相关性排序 —— 用户说的"不够顶尖"可能还有别的成分没覆盖。
- 虚词表是**人工维护**的（约 50 个中文 2-gram + 50 个英文停用词），覆盖不到所有口语说法。
- 网络搜索本身依赖本地 SearXNG / local-lite 的索引质量（第 33 轮已确认只走 Bing 中国
  索引），**上游索引不行，这里再排也有限**。

## 63. 用户第 33 轮说的第二个症状：多词查询被截断成首个 token（第四十六轮）

### 63.1 症状复现

第 58 轮修了「本地 RAG 无关证据抢占前排」，但用户第 33 轮的抱怨里还有**另一半**没验：
**「多词查询被截断成首个 token——搜 phase vocoder phasiness… 返回的是"Phase 词典释义"」**。

这轮实测，**症状完全存在**：

| 查询 | 结果 |
|---|---|
| `phase vocoder phasiness reduction` | 8 条里 **0 条**含专业词：全是「PHASE 中文翻译：剑桥词典」「phase 是什么意思_爱词霸」「phase（英文单词）_百度百科」 |
| `"phase vocoder phasiness reduction"`（**加引号**） | 仍然 **0/8**，引号**完全无效** |
| `phase vocoder`（**只有 2 词**） | **4/8** 条命中：Wikipedia「Phase vocoder」、HAL 论文 |
| `phasiness reduction vocoder` | 4 条「2027年节假日怎么放假」（完全无关） |
| `python asyncio task cancellation` | 「Welcome to Python.org」「Download Python」「菜鸟教程 Python 基础教程」→ 退化到只剩 `python` |
| `音频 相位声码器 瞬态 改进` | 「音效素材_免费下载」「音频_百度百科」→ 退化到只剩 `音频` |

规律很稳定：**词越多越糟，2 词反而有效。**

### 63.2 修法：长查询自动拆成 2 词窗口

```
_split_long_query("phase vocoder phasiness reduction")
  → ["phase vocoder", "vocoder phasiness", "phasiness reduction"]

_expand_queries(...)  # 原查询仍发一次，再补 2 词窗口，总数 ≤ MAX_QUERIES(6)
  → ["phase vocoder phasiness reduction", "phase vocoder",
     "vocoder phasiness", "phasiness reduction"]
```

细节：
- 只拆**纯空格分隔**的 ≥3 词查询（中文不分词时拆不动，不乱拆）；
- 窗口要求"至少一个词长度 ≥4"（避免 `the of` 这类噪音窗口）；
- 窗口数超过上限时**优先保留靠后**的窗口（前面的词更通用、更容易命中词典页，
  靠后的更专指）；
- 短查询（≤2 词）与单词**一律不动**。

### 63.3 效果

| 查询 | 修前命中专业词 | 修后 |
|---|---|---|
| `phase vocoder phasiness reduction` | **0/8** | **5/20**（Wikipedia「Phase vocoder」、HAL 论文、GitHub tilk/vocoder: Phase vocoder in Haskell） |
| `python asyncio task cancellation` | 低（只剩 python 通识页） | **14/20**（asyncio 官方文档 3.9/3.15、菜鸟教程、GitHub） |
| `音频 相位声码器 瞬态 改进` | 0 | **0** —— 见下方诚实边界 |

### 63.4 中文长尾查不到：DAH 修不了，但必须说出来

`音频 相位声码器 瞬态 改进` 拆分后仍 0 命中：**上游中文索引（SearXNG → Bing 中国索引）
里根本没有「相位声码器」「瞬态」这些语料** —— 这是第 33 轮就确认的上游限制。

所以加了**检索覆盖度自检**（`_keyword_coverage`）：结果标题+摘要对查询**有信息量的词**
（英文 ≥4 字符 / 中文 2-gram）的覆盖率低于 50%，就写进 gaps：

```
缺口：检索结果对问题的关键词覆盖不足（14% < 50%）：上游可能只匹配了部分关键词，
      结果可能跑偏；换更短/更专的关键词重试
```

**不装"查到了"，而是明确告诉模型这批结果不可信。**

### 63.5 判据

| 检查 | 内容 |
|---|---|
| 长查询要拆 | 2 个真实长查询必须拆出预期窗口；短查询/单词**不许被拆**；总数 ≤ `MAX_QUERIES` |
| 专业词要能搜到 | 拆分后结果里必须出现专业词（拿不到网络时 skip，不假装验过） |
| 覆盖不足要报 | 上游只返回无关结果时，gaps 必须含「覆盖不足」 |
| 覆盖度函数要准 | 只命中第一个词时覆盖度必须低，命中专业词时必须高 |
| 多查询都要发出 | `queries` 数组里每一条都必须真的发出去 |

`tests/test_search_quality_verify.py` **9 条**：5 项单点 + 全项通过 + **3 条"判据有牙"**
（关掉拆分、对短查询也拆、静默吞掉覆盖不足——都必须被抓）。

### 63.6 门禁

| 位置 | 内容 |
|---|---|
| `dah/bridge/web.py` | `_split_long_query` / `_expand_queries` / `_keyword_coverage` + `KEYWORD_COVERAGE_MIN` |
| `data/verify_search_quality.py` | 5 组检查 |
| `tests/test_search_quality_verify.py` | 9 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `search_quality` 项并进 `hard_names`；`step_total` 43 → 44 |

### 63.7 诚实边界

- **上游索引质量没变**：仍是 SearXNG → Bing 中国索引（+ mwmbl）。中文技术长尾词
  （「相位声码器」「瞬态」）依然搜不到 —— 本轮只解决"长查询退化成首词"，不解决索引覆盖。
- 拆窗策略是**启发式**（2 词、靠后优先、每窗至少一个长词），没做系统评估；
  不同语言/领域最优策略可能不同。
- 拆窗会**增加查询条数**（最多 6 条），每次搜索的网络成本与耗时上升
  （实测约 4~6 秒/查询组）。
- 覆盖度只用 `title + snippet`，不含正文；抓不到正文时（`fetched=False`）覆盖度会偏低，
  可能误报「覆盖不足」。
- 引号短语检索**上游不支持**，本轮绕过去了（靠拆窗），但没有修上游。
- 判定"专业词命中"依赖人工给的 keyword 列表（`vocoder`/`phasiness`/`cancellation`），
  判据不是自动化的语义评估。

## 64. `deliver`：`params.task` 给了却说"需要 task"（2026-11-24 第四十七轮）

### 64.1 缺陷：参数放对地方反而取不到

```
{"action":"deliver","params":{"task":"做一个命令行待办工具"}}
旧：结论：deliver 需要 task（需求描述）或 params.spec_path     ← 用户明明给了
```

根因：`task` 是 **MCP 顶层保留字段**，`_merge_params` 不会把顶层 `task` 并进 `params`
（`_RESERVED_ARGS` 里）；而 handler 只读**顶层** `task` 参数 + `params.text`。

| 写法 | 旧行为 |
|---|---|
| `{"action":"deliver","task":"…"}` | ✅ 能取到 |
| `{"action":"deliver","params":{"task":"…"}}` | ❌ 取不到 |
| `{"action":"deliver","params":{"text":"…"}}` | ✅ 能取到 |

而 `params` 才是 MCP schema 的**正规字段**（`action/task/params/budget_tokens` 四字段之一），
模型按 `params` 风格写是非常自然的 —— 于是"给了需求却说没给"。`diagnose` 有 params 回退，
`deliver` 没有，这是不一致。

修法：补 `params.task` / `params.requirement` / `params.goal` 回退，与 `diagnose` 对齐。

### 64.2 确认正确的性质（本轮钉住，全是好行为）

| 场景 | 行为 |
|---|---|
| 空需求 | 失败 + 给最小示例 |
| 需求模糊（「帮我做个系统」） | **失败 + 回澄清问题**，不硬做 |
| 模糊 + `assume=true` | 按默认假设做，**声明"合成蓝图"是模板生成、非 LLM 定制** |
| `modules=N` | 真生成 N 个模块（3→3 个 `mod_01..03`、8→8 个，SPEC 声明一致） |
| `kind=crud-cli` | 走对应蓝图 |
| 坏 `spec_path` | 失败 + 提示先 `action=spec` |
| `cleanroom=true` | 也能交付成功 |

**交付产物是真能跑的**（我独立验的，不采信门禁的话）：

```
cd data/trash/mod3
python -m pytest -q                 → exit 0，25 passed
python main.py --help               → exit 0
  usage: synth-crud-03… SUBCOMMAND ...
    add        新增记录
    …
```

179 个文件、`synth06/mod_01..06/{models,store}.py`、`run.bat`、`README.md`、
`.guard/logs/gate_*/{compile,integration,pytest,entry}.log`（4 道门禁的真实日志）。

### 64.3 关键集成验证：verify 认得 deliver 的项目

之前担心"`deliver` 用 `.dah/plan.json`，`verify` 走 guard sidecar，两套系统对不上"。
**实测结论：是打通的。**

```
deliver workspace=data/trash/t1 … → 交付成功（门禁已过）
verify  workspace=data/trash/t1 milestone=1 → 门禁通过
```

即 `deliver` 内部会写 guard 的 project 绑定与 plan，`verify` 能读到并成功过门禁。
这条链路值得单独钉住（判据里的 `check_verify_recognizes`）。

### 64.4 判据

| 检查 | 内容 |
|---|---|
| 两种写法都认 | 顶层 `task` 与 `params.task` 都必须能交付（不许报"需要 task"） |
| 空/模糊要诚实 | 空需求失败给示例；模糊需求**必须失败并给出问句**，不许硬做 |
| assume 要声明 | `assume=true` 真交付，且正文必须出现「假设/合成/默认」之一 |
| **产物独立能跑** | 不采信门禁：自己跑 `pytest`（exit 0）+ `main.py --help`（exit 0 且含 `add`） |
| **verify 要认** | `deliver` 建的项目，`tool_gate` 必须返回 `passed` |
| 坏 spec_path | 诚实失败 + 指出用 `action=spec` |

`tests/test_deliver_verify.py` **10 条**：6 项单点 + 全项通过 + **3 条"判据有牙"**
（去掉 params 回退、空壳报成功、模糊需求硬做——都必须被抓）。

### 64.5 门禁

| 位置 | 内容 |
|---|---|
| `dah/toolgroup.py` | `_act_deliver` 补 `params.task/requirement/goal` 回退 |
| `data/verify_deliver.py` | 6 组检查（含独立 subprocess 跑产物、直接问 `tool_gate`） |
| `tests/test_deliver_verify.py` | 10 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `deliver` 项并进 `hard_names`；`step_total` 44 → 45 |

### 64.6 诚实边界

- **交付内容本质是"确定性合成蓝图"**（`crud-cli` / `data-report` 两种模板），不是 LLM 定制的
  业务逻辑：模块名、字段、子命令都是模板语义。`deliver` 正文会声明这一点，但产物看起来
  像"一个完整的待办工具"，容易被误当成定制实现。
- 判据只验 `crud-cli` + `modules=3` 这一条路径；`data-report` 与更大 `modules` **未逐个验**。
- `cleanroom=true` 只验了"能成功"，**没验**它真在干净 venv 里装依赖（耗时数分钟）。
- 交付是**长任务**（本次实测 ~44 秒 / 45 个任务；验收里给了 900s 超时）。
- `modules` 参数实测生效（3→3、8→8），但**上限 30**、下限 3，超范围会被 clamp 而不报错。
- 判据用 subprocess 跑产物，依赖当前解释器（`sys.executable`）—— 换 Python 版本行为可能不同。

## 65. 一整类缺陷：`params` 风格传参（2026-11-24 第四十八轮）

### 65.1 从一处缺陷到一类缺陷

第 60 轮在 `deliver` 上抓到：

```
{"action":"deliver","params":{"task":"做一个待办工具"}}
旧：结论：deliver 需要 task（需求描述）…      ← 用户明明给了
```

根因：`task` 属于 MCP **顶层保留字段**（`_RESERVED_ARGS = {action, task, params, budget_tokens}`），
`_merge_params` 不会把它并进 `params`；而 handler 只读顶层 `task` + `params.text`。

`params` 才是 MCP schema 的正规字段（顶层只有 `action/task/params/budget_tokens` 四个），
模型按 `params` 风格写非常自然 → **所以这不可能只有 deliver 一处**。

### 65.2 系统性对账：28 个 action

对每个 action 给一份**完整**参数，整体放顶层 vs 整体放 `params`，断言 ok 与结论首行一致。

```
diagnose ok/ok   think ok/ok   reason ok/ok   context ok/ok   text ok/ok
data ok/ok       calc ok/ok    research ok/ok  decode ok/ok   learn ok/ok
recall ok/ok     store ok/ok   file ok/ok     sys ok/ok      time ok/ok
net ok/ok        media ok/ok   doc ok/ok      flow ok/ok     spec ok/ok
report ok/ok     design ok/ok  capability ok/ok  help ok/ok   bigproject ok/ok
code ok/ok       vision ok/ok  computer ok/ok
→ 全部一致（28 个 action；加 --with-deliver 是 29 个）
```

**结论：`deliver` 是唯一一处，其余 27 个 action 本来就对。**

### 65.3 审计方法上的坑（差点误报 7 处缺陷）

第一版审计逐键把"主输入"提到顶层、**其余键留在 params 里不传**，于是比的是**不同的
参数组合**：

| 假阳性 | 真实原因 |
|---|---|
| `file.sub` 顶层 FAIL | 顶层只传了 `sub`，没传 `path` → 当然报"缺少 path" |
| `file.lines` 顶层 FAIL | 只传 `lines`，没传 `path` |
| `file.path` 行数不同（60 vs 3） | 顶层没传 `lines`，走了默认 60 行 |
| `recall.sub` 结论不同 | 顶层没传 `sub` → 走默认 `capture`；params 传了 `search` |
| `store.sub` 结论不同 | 顶层没传 `key` |

**审计方法错，不是产品错。** 正确做法：**完整参数集整体换位置**，一次只变一个维度。
这个教训写进了审计脚本的 docstring 和测试注释里。

### 65.4 有牙测试为什么一开始不咬

第一版有牙 fake 是"只认顶层、不看 params"，但两种写法结果**一样**（都是 FAIL）——
因为 `_merge_params` 会把**非保留**键并进 params，所以两种写法在 handler 层面几乎无法
区分；**唯一的差别是保留字段 `task`**（它永远不并入 params）。

所以有牙 fake 必须**依赖 `task`**：

```python
def top_only(task, params, budget):
    if not task:                                  # params 风格时 task 为空
        return {"ok": False, "conclusion": "需要 task…"}
    return {"ok": True, "conclusion": "交付成功"}
```

→ 顶层写法通过、params 写法失败 → 判据必须报不一致。这才真的咬得住。

### 65.5 判据

| 检查 | 内容 |
|---|---|
| 全量等价 | 28 个 action 的顶层/params 结果必须一致（`--with-deliver` 时 29 个） |
| 覆盖面 | `CASES` 不得少于 25 个 action（防止审计缩水成"只测 3 个"） |
| 关键动作在内 | `file`/`learn`/`data`/`text`/`diagnose`/`think` 必须在审计范围 |
| **有牙 1** | 只认顶层 `task` 的 handler（deliver 原 bug 形态）必须被抓 |
| **有牙 2** | 两种风格结论不同（即使都 ok）也必须被抓 |

`tests/test_param_style_audit.py` **7 条**（含 2 条有牙 + 2 条覆盖度守卫）。

### 65.6 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_param_style.py` | 28 个 action 等价审计（长任务 `deliver` 走 `--with-deliver`） |
| `tests/test_param_style_audit.py` | 7 条（含 2 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `param_style` 项并进 `hard_names`；`step_total` 45 → 46 |

### 65.7 诚实边界

- 只验"两种写法**结果一致**"，**不验**哪种写法更该被支持：`task` 作为保留字段不并入
  `params` 是框架设计，本审计只是保证 handler 别只认一边。
- 每个 action 只验**一条**代表用例（不是全参数组合），某个 handler 换一组参数仍可能
  只认一边 —— 覆盖面靠"28 个 action × 典型路径"，不是穷举。
- `deliver` 默认不跑（长任务约 1 分钟），需要 `--with-deliver`；验收里跑的是默认集。
- 审计依赖真实环境（`data/trash/mod3` 存在与否影响 `bigproject` 那条），换机器可能需调整。
- 只覆盖 28/31 个 action（`vision`/`computer` 需要硬件，另三个长任务动作未纳入）。

## 66. 示例自己就跑不通，模型怎么教都教不会（2026-11-24 第四十九轮）

### 66.1 这轮验的是什么

用户纪律写的是「教导必须**可执行**」。但"可执行"有两层：

1. 有「下一步」那一行 —— `fuzz_dispatch.py` 早就验了；
2. **示例 JSON 自己真的能跑通** —— **从来没验过**。

第 2 层才是模型实际照抄的东西。示例若指向不存在的文件、或用 `"..."` 占位，模型照抄就
再次失败，用户体感就是"这工具怎么教都教不会"。

这轮把 31 个 action 的 `example` 逐个真跑一遍，抓到 **5 处不可执行**。

### 66.2 五处缺陷

| action | 原 example | 实际结果 |
|---|---|---|
| `code` | 指向 `data/projects/demo` | `ValueError: not-found: '.'` |
| `doc` | 读 `data.xlsx` | 「文件不存在：<repo-root>\data.xlsx」 |
| `media` | 读 `a.png` | 「文件不存在：<repo-root>\a.png」 |
| `spec` | `text: "..."` | 「需求还不够明确，不冻结规格」 |
| **`deliver`** | 无 `workspace` | **同一示例第二次跑必失败**（详见下） |

修法（都改成**本机一定跑得通**的示例）：

| action | 新 example | 结果 |
|---|---|---|
| `code` | `workspace="."`, `path="dah/toolgroup.py"`, `symbol="dispatch"` | `结构解读 dah/toolgroup.py::dispatch` |
| `doc` | `write-xlsx` 写 `data/trash/demo.xlsx`（不依赖已有文件） | `已写 data\trash\demo.xlsx（2 行 × 2 列，1.6 KB）` |
| `media` | `data/demo/ui_demo.png`（仓库自带样例图） | `PNG 1440x1100（RGB，8bit）` |
| `spec` | 真实需求文本 | `status=frozen，校验问题 0 条` |
| `vision` | 改成 `sub="screenshot"`（自己截图，零依赖） | `视觉检查成功` |

### 66.3 `deliver` 那处最重：同一示例第二次必失败

```
deliver {"task":"做一个命令行待办工具","params":{"assume":true}}
第 1 次：ok，交付成功
第 2 次：fail
  下一步：驱动器内部错误: RuntimeError: project_contract 失败:
          project_contract: GuardError: 契约已冻结 v1，但需求文本发生变化（哈希不同）
```

根因：没给 `workspace` 时默认目录是 `data/projects/<project_key>`，而 `project_key` 对
**中文需求**提不出英文词（`_project_key_from_title` 只认 `^([A-Za-z]...)`），于是统统落到
`project`。**第二个不同需求复用同一目录** → guard 发现契约哈希不符 → 拒绝。

而且错误被包成「驱动器内部错误: RuntimeError」——**模型完全看不出该怎么办**。

修法：默认目录名 = `project_key` + **需求哈希前 8 位**：

```
data/projects/project-992b94c9   ← 「做一个命令行待办工具」
data/projects/project-43fb8a00   ← 「做一个记账命令行工具」
```

同一需求幂等复用（第 1、2 次都成功），不同需求天然分开。

### 66.4 判据三态：BAD / ENV / OK

审计必须区分"示例本身错"与"环境跑不了"，否则「VLM 没部署」会被当成示例缺陷：

| 状态 | 含义 | 例子 |
|---|---|---|
| **BAD** | 示例本身错（照抄必失败） | 文件不存在、占位符、非法 JSON |
| **ENV** | 示例对，当前环境跑不了 | `VISION_TIMEOUT`、sidecar 不可用 |
| **OK** | 真的跑通 | — |

`deliver`/`verify`/`bigproject`/`flow` 属长任务，默认跳过（`--include-slow` 打开）。

**结果：31 个 example 全部可执行（默认集 27 个 + 长任务 4 个），BAD=0，ENV=0。**

### 66.5 判据

| 检查 | 内容 |
|---|---|
| 默认集全绿 | `audit_examples()` 的 BAD 必须为空，且跑通数 ≥20 |
| 三态分类 | ENV 类错误不许被判成 BAD |
| 占位符检出 | `<占位>` 这类示例必须判 bad |
| 非法 JSON | 必须判 bad |
| **有牙 1** | 把 `file` 示例换成不存在的路径 → 必须被抓 |
| **有牙 2** | 把 `spec` 示例换回 `"..."` → 必须被抓 |
| **有牙 3** | `deliver` 同一需求连跑两次都必须成功（默认工作区幂等） |

`tests/test_examples_audit.py` **8 条**（含 3 条有牙）。

### 66.6 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_examples.py` | 31 个 example 可执行性审计（三态分类） |
| `tests/test_examples_audit.py` | 8 条（含 3 条有牙） |
| `dah/toolgroup.py` | `code`/`spec`/`verify`/`vision` 示例；`deliver` 默认工作区带需求哈希 |
| `dah/kit/docops.py` `mediaops.py` | `doc`/`media` 示例改成不依赖预存文件 |
| `docs/DAH_DISPATCH.md` | 重新生成（示例变了） |
| `scripts/acceptance_v02.py` | 新增 `examples` 项并进 `hard_names`；`step_total` 46 → 47 |

### 66.7 诚实边界

- 只验 `ACTION_DOC[action]["example"]` 这一个字段：**子命令级的 `Sub(...)` 描述里的示例、
  失败时 `next_` 里的示例**只抽验了 10 个失败路径（都没问题），没有穷举。
- 示例可执行 ≠ 示例**恰当**：`doc` 示例改成 `write-xlsx` 后能跑通，但它演示的是"写"而不是
  原来想演示的"读"——**为了可执行牺牲了部分示例代表性**。
- `deliver` 默认工作区改成带哈希后，**旧目录 `data/projects/project` 的历史交付不会被复用**；
  想续跑老项目必须显式传 `workspace`。
- `vision` 示例改成 `screenshot` 后，`review` 子命令仍然要求 sidecar 能读到的路径
  （路径基准在 sidecar 侧），**这个坑还在**，只是示例不再踩它。
- 审计依赖本机真实资源（`data/demo/ui_demo.png`、`data/trash/mod3`），换机器要重新校准。

## 67. `budget_tokens` 真的在省 token 吗（2026-11-24 第五十轮）

### 67.1 为什么验这个

用户最初的核心动机（第 6 轮）就是：

> 「以节约 Token 的结构，**而且还能不损失性能**」

`budget_tokens`（120~4000，默认 600）就是这套设计的总闸门。但**从来没有跨全部 action
系统验过它是否真被遵守** —— 如果某个 action 无视 budget 直接吐 20KB，节约 token 的设计
整个就废掉，而模型每次调用都在烧上下文。

### 67.2 三层验证，全部通过

**第一层：预算梯度**（22 个 action × 三档 120/600/4000）

```
action          b=120    b=600   b=4000    增长
diagnose          237      546      547    +131%
think             199      749      750    +277%
file              276      877     1581    +473%
capability        238     1217     1515    +537%
calc              233      233      234      +0%   ← 固定内容，不增长是正确行为
time              241      241      242      +0%
media             187      187      188      +1%
```

增长派（`file`/`capability`/`think`/`diagnose`）随预算展开细节；固定派（`calc`/`time`/
`media`/`store`）内容本来就短，+0% 是**正确**行为，不是缺陷。

**第二层：低预算不爆炸** —— 120 预算下最大输出 368 字符（`store`）。

**第三层：极端大输入也封顶**（这才是关键）

| 场景 | b=120 | b=600 | b=4000 | 带截断提示 |
|---|---|---|---|---|
| `file` 读 **20 万字节** | **239** | 697 | 948 | ✅ |
| `text` stats 长文本 | 257 | 402 | 403 | ✅ |
| `text` 前 5000 行 | 311 | 383 | 384 | ✅ |
| `data` 解析大 JSON | 196 | 196 | 197 | （只给摘要，本就短） |

20 万字节的文件，`budget=120` 下只吐 **239 字符**，而且明说：

```
结论：读了 …（102888 字符, utf-8）：共 4000 行，本次显示第 1-60 行（60 行）；
      加大 budget_tokens 或查看 log 里的 data 可拿全文
  …（另有 7 行关键信息已省略）
  …（另有 3 条证据已省略）
下一步：需要整份内容时加大 budget_tokens，或看 log 的 data.text
```

**这就是"节约 token 且不损失性能"的具体形态**：想看的给你看，看不全的明确告诉你
"还有多少被省略、怎么拿"。

### 67.3 一个重要的架构发现

验有牙测试时发现：**就算某个 handler 完全无视 budget 返回 2000 行，也炸不了上下文** ——
因为渲染层 `_fit_text` 会按预算重新裁剪（`key` 行、`evidence` 条、结论/下一步）。

```
handler 返回 2000 行 → dispatch → _fit_text 裁到预算内 → 240 字符
```

**`_fit_text` 是"节约 token"的最后一道防线。** 所以"预算失效"的唯一真实失效模式是
**裁剪层坏掉**，而不是某个 handler 不听话。有牙测试因此必须攻击 `_fit_text`（这才咬得住）。

### 67.4 判据

| 检查 | 内容 |
|---|---|
| 预算梯度 | 22 个 action 在 120/600/4000 下行为正常；**预算涨 33 倍而输出一字不变且内容不短** 判为无视预算 |
| 大输入封顶 | 20 万字节文本在 b=120 下 ≤3000 字符，且含「另有/已省略/加大 budget/查看 log」之一 |
| 最大预算受控 | b=4000 下输出 ≤2 万字符（预算是上限不是起点） |
| 越界预算 | `budget=1/0/-5/99999` 都被 clamp，不崩、首行正常 |

`tests/test_budget_audit.py` **9 条**：4 项单点 + 全项通过 + 预算真的起作用 + **3 条有牙**
（裁剪层失效导致爆炸、大文件不截断、截断静默无提示——都必须被抓）。

### 67.5 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_budget.py` | 4 组检查（22 个 action 梯度 + 大输入封顶 + 越界 clamp） |
| `tests/test_budget_audit.py` | 9 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `budget` 项并进 `hard_names`；`step_total` 47 → 48 |

### 67.6 诚实边界

- 只验**输出长度**受预算约束，**没验**"内容质量是否随预算提升"：高预算给更多细节，
  但"更有用"与否没有客观判据。
- 判据里的 3000/2 万字符阈值是**经验值**（120 tokens ≈ 480 字符，留 4~6 倍给中文与表格），
  没有做严格的 token 计量（`est_tokens` 与真实分词器可能有偏差）。
- 只覆盖 22 个 action 的**一条**代表用例：同一个 action 换输入（例如 `file` 读二进制、
  `data` 查 JSONPath）可能表现不同。
- "预算涨 33 倍输出不变"这条判据会把**本来就该固定长度**的 action 误判（所以我加了
  `FIXED_SHORT=500` 下限），但这个阈值同样是经验值。
- `deliver`/`verify` 这类长任务没纳入（耗时太长），它们的预算行为**未验**。

## 68. 路由准确率：首次度量，74.4% → 训练 100% / 独立 67.6%（2026-11-24 第五十一轮）

### 68.1 为什么这是个大缺口

用户核心诉求（第 12 轮）：

> 「是让它在遇到问题、需要工具的时候，**可以想到 DAH 去调用**」

这需要两件事：① 模型知道有 DAH（`help`/`capability` 已验）；② **给了任务描述后，
路由能选对 action**。第 ② 件**从来没有被度量过** —— `verify_apirank.py` 验的是
**搜索结果排序**，不是 action 路由。

路由选错，模型会拿到不相关的工具结果，然后浪费一轮或得出错误结论。这就是
「DSH 用不好这个工具组」的具体形态。

### 68.2 首轮度量：43 条标注任务，74.4%

写了一批「自然语言任务 → 期望 action」的标注用例，测 `dispatch({"task": …})` 的自动路由，
拿到 **32/43 = 74.4%**。11 条错例：

| 任务 | 实际 | 期望 |
|---|---|---|
| `ModuleNotFoundError … 怎么修` | recall | diagnose |
| `这几个数加起来是多少：1.5, 2.25, 3.75` | **（空）** | calc |
| `这个 CSV 有多少行、求和是多少` | calc | data/text |
| `把这个 Excel 转成 CSV` | data | doc |
| `把这个 Markdown 转成 HTML` | **（空）** | doc/text |
| `把这两个文件不一样的对方找出来` | code | file/text |
| `记一下这次踩的坑` | code | learn |
| `我上次说过的那个参数是什么` | research | context/recall |
| `帮我跑一下这个项目的测试` | deliver | code/verify |
| `把这张图缩小到一半` | **（空）** | media |
| `calc 这个工具支持哪些函数` | calc | help |

诊断出四类根因：

| 类 | 例子 | 修法 |
|---|---|---|
| **A 关键词缺失**（0 分 → 空路由） | `加起来`、`Markdown 转成`、`图缩小` | 补口语词 |
| **B 弱信号压强信号** | `怎么修+3` 把 `ModuleNotFoundError` 挤到 recall | 异常类型给 diagnose 3 分 |
| **C 平局 `_PRIORITY` 决错** | `CSV 求和` calc=data=3；`Excel 转 CSV` data=doc=3 | 区分「算统计」与「纯算术」 |
| **D 自指抢词** | `calc 支持哪些函数` 被 calc 自己抢走 | `支持哪些`/`哪些函数` 给 help |

### 68.3 三轮调词后的三套数字（诚实报告）

| 数据集 | 用途 | 准确率 |
|---|---|---|
| 训练集 43 条 | 用它诊断并补词 | **43/43 = 100%** |
| 留出集 38 条 | 第一轮泛化检验（中途也参与调词） | **38/38 = 100%** |
| **独立集 34 条** | **写完不调词** | **23/34 = 67.6%** |

**前两套的 100% 是过拟合。只有第三套 67.6% 是可信的泛化能力。**

这个对照本身是本轮最有价值的部分：如果只看前两套，会误以为路由已经完美；
独立集一测就掉到 67.6%，说明**关键词子串匹配路由的本质上限就在 ~70%**，
继续针对错例加词只会继续过拟合 —— 所以**到此为止，不再调词**。

### 68.4 误差来源（已确认，不是猜的）

| 来源 | 例子 |
|---|---|
| **子串误命中** | 「这份 ini 配置**有哪些**段」命中 `help` 的 `有哪些` → 落到 help |
| **长尾说法无覆盖** | 「这**台机器有几个核**」（应 `sys`）没有任何关键词 |
| **同义改写** | 「把这段里的**链接**都挑出来」（应 `text`）没有 `链接` 词 |

反向也验过（重要）：**完全无命中时行为是对的** —— `classify` 返回空，`dispatch` 诚实报
「没能从任务文本路由出 action：今天天气不错」，**不是乱兜底到 help**。

### 68.5 对 DSH 的实际含义

**模型不该依赖自动路由去猜 action。** 正确用法：

1. 知道该用什么 → **显式传 `action`**（主路径，28 个 action 的传参等价性已在 §65 验过）；
2. 不知道 → 先 `help query=<关键词>` 查（§57 已把无效查询压到 283~370 字符），再显式传；
3. 只传 `task` 让它自动路由 → 当**兜底**，接受 ~70% 准确率。

这条已经写进 `docs/BENCH.md` 与本审计的输出尾部。

### 68.6 判据

| 检查 | 内容 |
|---|---|
| 达到基线 | 训练集 ≥95%、独立集 ≥60% |
| 训练集高 | 单独断言，低于 95% 报缺陷 |
| 独立集达标 | 只要求 ≥60%（**不要求 100%**，那才是真实能力） |
| 无信号诚实 | 无关键词命中时 `classify` 必须返回空、dispatch 必须诚实失败 |
| **有牙 1** | 清掉 calc/diagnose/decode 关键词 → 训练集必须掉下 95% |
| **有牙 2** | `classify` 永远返回 help → 独立集必须掉下 60% |
| **有牙 3** | `route_of` 恒返回 `?` → 两组命中数必须归零 |

`tests/test_routing_audit.py` **7 条**（含 3 条有牙）。

### 68.7 门禁

| 位置 | 内容 |
|---|---|
| `data/audit_routing.py` | 训练集 43 + 独立集 34 + 双门槛 |
| `tests/test_routing_audit.py` | 7 条（含 3 条有牙） |
| `dah/toolgroup.py` | 新增 `_ROUTE_BOOST`（按四类根因补词，带注释说明为什么加每个词） |
| `dah/kit/{docops,mediaops,dataops}.py` | 补 doc/media/data 的口语词 |
| `scripts/acceptance_v02.py` | 新增 `routing` 项并进 `hard_names`；`step_total` 48 → 49 |

### 68.8 诚实边界

- **67.6% 是这套方法的能力上限**，不是"接近完成"。要真正提升必须换方法
  （语义向量检索 / 小模型分类器 / 让模型自己看 `help` 选），不是继续加词。
- 标注集是我自己写的：**期望 action 本身带主观性**（例如「帮我跑一下测试」算 `code` 还是
  `verify` 都可以），所以准确率数字有 ±几条的弹性。
- 独立集 34 条**样本量小**，67.6% 的置信区间很宽（真实值可能在 55%~80%）。
- 只测**单轮、单意图**任务；真实任务常是复合意图（「先读文件再统计再写报告」），
  这类路由表现**未验**。
- 调词只动了关键词表，**没动打分机制**（仍是累加 + `_PRIORITY` 平局），
  所以"子串误命中"这个系统性缺陷还在。

## 69. `flow` 里模板变量被当成"写错的跨步引用"（2026-11-24 第五十二轮）

### 69.1 这轮为什么测 flow 的端到端

上一轮我说过「路由的关键词方法上限约 70%，要提升必须换方法」。这轮先试了 n-gram
相似度路由——**11 条盲集错例只覆盖 4 条，比关键词还差**，且有噪声（`记住…venv 在 E 盘`
被 `code` 以 1.63 分抢走）。这条路投入产出比低，放弃。

转向更直接衡量「效率」的角度：**`flow` 是唯一能一次调用跑完多步的手段**，一次跑通的
比率直接决定能省多少次 LLM 往返。第 54 轮只验了它的变量语法与失败语义，**没验端到端**。

结果：8 个真实多步任务 **8/8 = 100%** 跑通（平均每任务省 2.1 次往返）。

**但顺手抓到一个会白烧往返的缺陷。**

### 69.2 缺陷：模板变量被误报成"没有来源"

```
flow run steps=[
  {"action":"text","params":{"sub":"template","text":"hello ${name}",
                             "vars":{"name":"world"}}}
]
旧：结论：1 步全部完成（失败 0 步，0.00s）；有 1 条警告，结果可能不可信（见关键区）
    ⚠ 第 1 步的 ${name} 没有来源（这一步之前导出的变量：（无））→ 已按字面量使用，结果不可信
    下一步：修掉警告里点名的问题后重跑，当前结果不可信
```

`${name}` 是 **`text.template` 自己的占位符**（由同一步的 `params.vars` 提供），
**不是 flow 的跨步引用**。

对比单独跑 `text.template`：`模板渲染完成：1 个变量全部填充` + `已填：name` + `hello world`。

**值其实完全正确**，但正文写着"结果可能不可信""重跑" —— 模型会以为失败，
**白烧一轮甚至几轮往返**。这是效率上的真实损耗，不是措辞问题。

### 69.3 第一次修过了头（值得记下来）

第一版改法：`only_known=True` —— **只替换作用域里已有的头名**，其余一律不动也不报警。

结果：**7 个既有测试红了** —— 真正该报的 `${s.conclusion}`（`s` 未导出）也不报了，
变成"静默按字面量算成功"，那是最危险的失效模式（看起来成功、值是错的）。

### 69.4 最终修法：只看同一份 params

```python
def _local_template_names(params) -> set[str]:
    """本步 params 里由下游 action 自己提供的模板变量名。"""
    for key in ("vars", "labels", "columns", "fields", "mapping"):
        # 收集 dict 的 keys / list 的元素
```

判据：占位符头名在 `local_names` 里 → 原样保留且**不记 missing**。

关键性质：**只看同一份 params**。所以：

| 场景 | 结果 |
|---|---|
| `text.template` + `vars={"name":…}` + `${name}` | 不报警，正常渲染 ✅ |
| `calc` + `${s.conclusion}`（`s` 未导出） | **仍然报警/失败** ✅ |
| 同一流水线里 `${1.data.value}`（合法跨步）+ `${name}`（模板变量） | 两者都对 ✅ |
| `calc` + `labels=["甲","乙"]` | 无多余警告 ✅ |

### 69.5 判据

| 检查 | 内容 |
|---|---|
| 模板变量不误报 | `text.template` 的 `${name}` 不许出现在 warnings、正文不许有「不可信」「⚠」，且渲染必须成功 |
| 写错的引用仍报警 | `${s.conclusion}`（`s` 未导出）必须报警或失败即停 |
| 混合用例 | 同一流水线里既有模板变量又有合法跨步引用，都要正确 |
| labels 不误报 | 带"自提供变量"的其它参数同样不该误报 |

`tests/test_flow_template_verify.py` **8 条**：4 项单点 + 全项通过 + **3 条有牙**
（关掉白名单、过度抑制、值被吞掉——都必须被抓）。

### 69.6 门禁

| 位置 | 内容 |
|---|---|
| `dah/kit/flowops.py` | `_local_template_names`；`_substitute`/`_replace_var` 增加 `local_names` |
| `data/verify_flow_template.py` | 4 组检查 |
| `tests/test_flow_template_verify.py` | 8 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `flow_template` 项并进 `hard_names`；`step_total` 49 → 50 |

### 69.7 诚实边界

- `_local_template_names` 只认 5 个约定参数名（`vars`/`labels`/`columns`/`fields`/`mapping`）：
  **未来新 action 若用别的参数名提供模板变量，会重新误报**。
- 端到端 8/8 是我设计的 8 个任务，**不是随机抽样**：真实任务的步数、跨步字段深度、
  失败重试都会更复杂。
- 只验"一次跑通的比率"，**没验**"跑通的结果是否真的正确"（除了 8 个任务里的简单断言）。
- n-gram 路由试过但效果差（4/11），**没有留代码**，只在本文档记录结论。
- `flow` 仍有 12 步上限、禁止递归 —— 更长的流水线得拆多次调用，那部分往返省不掉。

## 70. 第一次真正验证「重启 DSH 之后会发生什么」（2026-11-24 第五十三轮）

### 70.1 这轮的关键转变

连续几十轮，我每轮结尾都写「常驻 MCP 仍是旧代码，建议重启 DSH」—— 但**重启之后的真实
MCP 路径从来没有验证过**。

如果接线有问题（导入失败、schema 不符、`tools/list` 缺项、`tools/call` 返回结构对不上），
用户重启后拿到的是一个坏工具，**而所有进程内测试都是绿的**。

这轮补上了：用 subprocess 起真实 stdio 服务端，按 MCP 规范发 JSON-RPC。

### 70.2 抓到的第一处：起错了模块

```
第一版：python -m dah.mcp_server
→ tools/list: 23 个工具 → ['intent','clarify','spec','plan','run','gate',…]
→ tools/call(dah/calc): 未知工具: dah
```

`dah.mcp_server` 是 **完整模式（23 个工具）**，根本没有 `dah`/`dah_help`。
而 DSH 配置里 group 模式用的是**另一个模块**：

```
$ python scripts/install_mcp.py --check
  - 模式: group（模块 dah.toolgroup；期望 group）
```

改成 `python -m dah.toolgroup` 后：

```
[ok ] initialize: dah v1.2.0 protocol=2024-11-05
[ok ] tools/list: 2 个工具 → ['dah', 'dah_help']
[ok ] tools/call(dah/calc): DAH[calc] ok 0.0s budget=400
[ok ] tools/call(dah_help): DAH[help] ok 0.0s budget=600
```

**教训：验证"用户实际路径"必须用配置里真实写的那个模块，不能用"看起来像入口"的那个。**

### 70.3 抓到的第二处：calc 不认整句任务

```
tools/call(dah/自动路由): task="算一下 12% * 300"
旧：DAH[calc] fail → 结论：计算失败：不认识的字符：'算'（位置 0）
```

路由**正确选中了 calc**，但把整句自然语言当表达式 eval。模型只传 `task` 时必然踩到。

修法：只在**表达式来自 task** 时抽取算式（`params.expr` 原样使用）：

```python
if from_task:
    expr = _extract_expression(expr) or expr
```

`_extract_expression` 先处理**中文数学句式**（有确定语义，不能靠"取最长片段"猜）：

| 句式 | 转成 | 修前 | 修后 |
|---|---|---|---|
| `300 的 18% 是多少` | `300*18%` | **`18%` = 0.18（丢了 300，语义错）** | **54** |
| `1.05 的 12 次方等于几` | `1.05**12` | 不认识的字符 '的' | **1.79585632602** |
| `2 的平方` / `3 的立方` | `2**2` / `3**3` | 同上 | 正确 |
| `根号 2` / `2 开方` | `sqrt(2)` | 同上 | 正确 |

其余情况走保守策略：只保留表达式合法字符、取最长且含运算符的一段；抽不出来就沿用原文
（保持原有报错行为）。

### 70.4 两处"第一次修过头"

**① 无差别抽取**：`params.expr` 也走抽取 → `round(0.125, 2)` 被拆成"表达式不完整"
（`round(0.125, 2)` 里的 `,` 不在合法集里）。修：加 `from_task` 门禁，`params.expr` 原样用。
**2 个既有测试红**才发现。

**② 表达式识别误判**：第一版判据 `2026-11`（日期）被当成算式；`sqrt(2)` 因"只有 1 个数字"
被漏判。改成"含强运算符（`+ * / %` `**`）或白名单函数名，且不是 `数字-数字` 日期形态"。

### 70.5 另一处判据错误（我自己的）

冒烟测试第一版把 `dah_help` 也要求有 `task`/`params` 字段 —— 但 `dah_help` 的设计就是
**只查目录**（只有 `query`）。修判据：`dah` 要有 `task/params/action/budget_tokens`，
`dah_help` 只要有 `query`。

### 70.6 判据

| 检查 | 内容 |
|---|---|
| 冷启动全链路 | initialize（声明 tools 能力）/ tools/list / tools/call × 4 / stderr 无 Traceback |
| group 模式 2 工具 | `tools/list` 必须恰好是 `["dah", "dah_help"]` |
| schema 正确 | `dah` 有 4 个字段；`dah_help` 有 `query` |
| Decimal 精度 | 经 MCP 调用 `0.1+0.2` 仍得 `0.3` |
| 自动路由 | `task="算一下 12% * 300"` 必须走 calc 且成功 |
| 失败路径 | 必须标 `fail` 且带「下一步」 |
| calc 整句 | 4 种中文句式必须算对；`params.expr` 不许被改动；裸算式必须路由到 calc；日期不许误判 |

`tests/test_mcp_smoke_verify.py` **9 条**（含 3 条有牙：起错模块、关掉抽取、过度抽取）。

### 70.7 门禁

| 位置 | 内容 |
|---|---|
| `data/smoke_mcp_stdio.py` | 真实 stdio MCP 客户端 + 6 项断言 |
| `tests/test_mcp_smoke_verify.py` | 9 条（含 3 条有牙） |
| `dah/toolgroup.py` | `_extract_expression`（中文数学句式 + 保守抽取）、`_looks_like_expression`、calc 的 `from_task` 门禁 |
| `scripts/acceptance_v02.py` | 新增 `mcp_smoke` 项并进 `hard_names`；`step_total` 50 → 51 |

### 70.8 诚实边界

- 冒烟测试只走 **stdio** 路径，**没验** `toolCallTimeoutMs`（配置里 300s）、并发调用、
  超长任务被打断的行为。
- `_extract_expression` 只覆盖 **6 种中文句式** + 保守抽取：更复杂的自然语言
  （「先把 3 万乘以 1.13 再除以 12」）**抽不出来**，会沿用原文并诚实报错。
- `_extract_expression` 是**启发式**：「1.05 的 12 次方」能对，但「1.05 的（12-1）次方」
  这类嵌套抽不出来。
- 冒烟测试跑一次约 3~5 秒（起子进程 + 6 次往返），验收里给了 300s 超时。
- 仍然**没有验证**用户 DSH 进程里那个常驻 MCP 实例（无法从内部观测），只能验证
  "用同样命令起一个新实例是好的"。

## 71. 只传 `task` 时，四个 action 把整句话当参数用（2026-11-24 第五十四轮）

### 71.1 为什么查这个

MCP 工具组入口 `dah` 最自然的用法是 **`{"task": "..."}`**（只给自然语言）——模型也常这么写。
上一轮发现 `calc` 在这条路径上把整句当表达式 eval（「不认识的字符：'算'」），指向一整类：
**handler 把整句 task 直接当结构化参数**。

这轮审计了 25 个 action 的「只传 task」行为，判定标准两条：

1. **做不到就明说缺什么**（失败信息要可操作）；
2. **做到了不许是垃圾**（成功时要有实质内容）。

### 71.2 四处缺陷

| action | 输入 | 旧行为 |
|---|---|---|
| `file` | 帮我读一下 README.md | `文件不存在：<repo-root>\帮我读一下 README.md` |
| `media` | 看看 data/demo/ui_demo.png 这张图多大 | 同上（整句当路径） |
| `doc` | 把这个 Excel 转成 CSV | 同上 |
| `data` | 解析一下这段 JSON：`{"a": 1}` | 「输入里没有 JSON 片段」 |

共同点：**task 被当成结构化的 path/text 直接使用**。

### 71.3 修法：新增 `dah/kit/nlintake.py`

| 函数 | 作用 |
|---|---|
| `extract_path(text)` | 按已知后缀定位，**向前扩展**目录/盘符字符，取最长候选 |
| `extract_json_text(text)` | 括号配对扫描（不是正则），能跨行、能处理嵌套 |
| `path_or_task(params, task, *keys)` | params 优先 → 抽路径 → **纯自然语言时返回空串** |
| `looks_like_natural_language(text)` | 含中文虚词/动词或有空白且非"带后缀路径" → 是自然语言 |

接入点：`fsops`（6 处）、`mediaops`、`docops`（4 处）、`dataops`。

**关键设计**：抽不出路径且 task 明显是自然语言时**返回空串**，让 handler 报
「缺少 path（要读哪个文件？）」——而不是把整句当路径去报「文件不存在：<整句>」。
后者既不说明原因也不给方向。

### 71.4 修后

```
[file]  帮我读一下 README.md        → 读了 README.md（14523 字符, utf-8）…     ✅
[file]  README.md                  → 读了 README.md …                        ✅
[media] 看看 data/demo/ui_demo.png → PNG 1440x1100（RGB，8bit）               ✅
[data]  解析一下这段 JSON：{…}      → JSON 解析成功（dict）                    ✅
[doc]   把这个 Excel 转成 CSV       → 缺少 path（要读哪个文件？）              ✅ 可操作
[media] 把这张图缩小到一半           → 缺少 path（要读哪个文件？）              ✅ 可操作
```

25 个 action **全部合格**。

### 71.5 两处我的判据错误（记下来）

1. **盘符丢失**：第一版 `extract_path("打开 E:/proj/main.py")` 返回 `/proj/main.py`
   —— 因为按空白切分后 `E:` 与 `/proj/main.py` 被分开。改成"定位后缀 → 向前扩展路径字符"。
2. **`vision` 假阳性**：结论「视觉检查成功」（6 个字）被判为"结论过短=垃圾"。
   但它确实做成了。修判据：短结论里含「成功/完成/已/通过/写/读/算/解析/状态」就放过。

### 71.6 判据

| 检查 | 内容 |
|---|---|
| 全量合格 | 25 个 action 只传 task 时，要么成功且有实质结论，要么失败信息含「需要/缺/请提供/补/示例」等可操作信号 |
| 路径抽取 | 3 种句式必须抽对；盘符不许丢；纯自然语言必须返回空串 |
| JSON 抽取 | 3 种句式（含嵌套）必须抽对 |
| params 优先 | 显式给的 path 必须压过抽取结果 |
| **有牙 1** | 关掉抽取 → `file` 必须被判为不可操作 |
| **有牙 2** | 关掉自然语言检测 → `path_or_task` 退回整句 |
| **有牙 3** | 让某 action "成功"但结论为空 → 必须被判为可疑 |

`tests/test_task_only_verify.py` **9 条**（含 3 条有牙）。

### 71.7 门禁

| 位置 | 内容 |
|---|---|
| `dah/kit/nlintake.py` | 新增（4 个函数 + 自然语言检测） |
| `dah/kit/{fsops,mediaops,docops,dataops}.py` | 接入抽取（fsops 6 处 / docops 4 处 / mediaops / dataops） |
| `data/audit_task_only.py` | 25 个 action 的合格性审计 |
| `tests/test_task_only_verify.py` | 9 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `task_only` 项并进 `hard_names`；`step_total` 51 → 52 |

### 71.8 诚实边界

- 审计用例是**我手写的 25 条**，覆盖每个 action 一条：换一种说法可能表现不同。
- `extract_path` 是**启发式**：无后缀的目录（「读一下 logs 目录」）抽不出来，会当自然语言
  → 报「需要 path」。这比猜错好，但也要模型补一次参数。
- `extract_json_text` 只找**第一个合法** JSON 片段：一句话里有两个 JSON 时只取第一个。
- 合格性判据靠**关键词表**（「需要/缺/请提供」）判断"可操作"：措辞里的
  「少了 X」这类表达可能漏判。
- 只验"失败可操作"与"成功有内容"，**没验**"成功的结果是否正确"（除了少数几条）。

## 72. 中文检索：英文源污染 + 试卷站权重（2026-11-24 第五十五轮，用户直接反馈）

### 72.1 起因

> 「就是网页搜索试卷的能力。我想搜一些高考试卷，它的试卷搜索能力好像很弱」

拿四条真实查询实测，结果里几乎没有试卷：

```
2024年高考数学全国卷真题   → 中国统计年鉴2024 / mdn Date 词条 / 「滨城名师」公众号
高考数学试卷 pdf          → github markitdown / crossref DOI / mdn PDF 词条 / mslearn 合并 PDF
2024 新课标 I 卷 数学 试题 答案 → crossref DOI 论文 / github LlamaFactory / mdn 418 teapot
北京高考英语真题下载        → 知乎 MCreator 闲聊 / mslearn SSMS / mdn autocomplete
```

### 72.2 缺陷 1：API 源被**通用英文词**触发

证据行自己就写着「路由：**没有英文实词**（中文占比 71%），英文源帮不上」——可见路由层
**知道**该跳过英文源，但 `api` 那条腿照样跑了：

```
高考数学试卷 pdf          → 证据行：api 查询：pdf
2024 新课标 I 卷 数学 试题 答案 → 证据行：api 查询：2024
```

根因在 `apis.py`：模块 docstring 第 41 行写的是设计意图

> 确定性选 1~3 个源；中文占比 ≥35% 时**一个英文源都不用**，直接交给 SearXNG。

但 `select()` 的实际判断是：

```python
eq = english_query(question)
if not eq:
    return [], "没有英文实词…"
```

**只看「有没有英文实词」，中文占比条件根本没实现。** 于是 `pdf`、`2024`、`word` 这些
出现在中文查询里的 ASCII token 就足以触发全套英文 API，拿它们去打 github / mdn / crossref。

**修法**：补上中文占比门槛 + 区分「通用英文词」与「真技术实体」。

```python
_CJK_DOMINANT = 0.35
_GENERIC_EN = frozenset({"pdf","doc","word","download","exam","paper","2024"…
                        "file","online","test","answer","book"…})
if cjk >= _CJK_DOMINANT:
    technical = [t for t in eq.split() if _is_technical_token(t)]
    if not technical:
        return [], f"中文占比 {cjk:.0%}…英文只有通用词（{eq}），英文源帮不上"
```

`_is_technical_token` 判否：纯数字、年份、`_GENERIC_EN` 里的词、`1080p` 这类数字+字母。

### 72.3 缺陷 2：SearXNG 的 `it` 类别没有语言闸门

`api` 清零后，结果里**仍然**有 mdn / microsoft learn：

```
北京高考英语真题下载 (cjk=1.00) → 命中源：bing,mdn,microsoft learn,sogou-mobile
                                → 结果 top：SQL Server Management Studio / autocomplete / MCreator
```

本机 SearXNG 实际启用的引擎：

```
360search, arxiv, bing, github, hackernews, mdn, microsoft learn, mwmbl
```

`search_all()` 的第二条腿固定用 `categories="it"` —— 这个类别里**全是英文技术源**。
拿纯中文查询去问它们，等于自己制造噪声，还把真命中的 sogou 结果挤出前三。

**修法**：中文占主导时，第二条腿改问中文引擎。

```python
CN_DOMINANT_CJK = 0.30
CN_SEARCH_ENGINES = "bing,360search"
cjk_heavy = cjk_ratio(question) >= CN_DOMINANT_CJK
if cjk_heavy:
    secondary_engines, secondary_categories = CN_SEARCH_ENGINES, ""
else:
    secondary_engines, secondary_categories = "", TECH_CATEGORIES
```

阈值 0.30 的依据：「怎么在 docker compose 里加 healthcheck」cjk=0.17，属于"中文里夹英文
技术名词"，**仍走 `it` 类别**；「北京高考英语真题下载」cjk=1.00、「高考数学试卷 pdf」
cjk=0.67，走中文引擎。

### 72.4 缺陷 3：试卷站只拿默认权重

`hit.PRIOR` 是域名权重表（默认 0.35）。`gaokao.cn`、`51jiaoxi.com` 这些**含试卷本体**的
站点没在表里，被 bing 噪声（知乎闲聊、无关论坛）挤下去。

补入中文教育/试卷站（这些站的页面**就是答案本身**）：

| 域名 | 权重 |
|---|---|
| gaokao.cn | 1.0 |
| zxxk.com / zujuan.xkw.com / dxzyw.com | 0.9～0.95 |
| eol.cn | 0.9 |
| 51jiaoxi.com | 0.9 |
| 21cnjy.com / jyeoo.com | 0.85 |
| renrendoc.com / gaokao.com | 0.85 |
| doc88.com / book118.com | 0.75 / 0.7 |
| wenku.baidu.com / wenku.docs.qq.com | 0.65 / 0.55 |

### 72.5 修后实测

```
2024年高考数学全国卷真题
  → 51jiaoxi 试卷 / 人人文库真题 / 原创力文档 / 21世纪教育网   ✅ 真试卷站进 top6
  → 2.0s（修前 8.1s）

高考数学试卷 pdf
  → gaokao.cn 真题 ×3 排 1/2/3 ✅
  → api 0（修前 api 0 但用的是 pdf 去查 gihub/mdn）

2024 新课标 I 卷 数学 试题 答案
  → gaokao.cn 真题 + 试卷页 /paper/504 ✅
  → 命中源只剩 mwmbl,sogou-mobile（mdn/mslearn/github 全消失）
```

**速度也顺带提升**：8.1s → 2.0s（少跑了一条必败的英文腿）。

### 72.6 判据

| 检查 | 内容 |
|---|---|
| 中文查询不触发英文源 | 6 条真实中文查询，`route_engines` 必须返回空列表 |
| 技术查询不被误杀 | 3 条技术查询（python 报错 / rust / docker compose）必须仍有英文源 |
| 通用词 vs 技术实体 | `pdf/word/2024/download/exam` 判否；`python/asyncio/docker/rust/zstandard` 判是 |
| 中文引擎清单 | 必须非空且不含 mdn/microsoft learn/github/hackernews/arxiv |
| 试卷站权重 | 5 个核心试卷域名权重必须 > 0.5（默认值） |
| 阈值区间 | `CN_DOMINANT_CJK` 必须落在 0.15~0.5 |

`tests/test_cn_search_verify.py` **9 条**（含 3 条有牙：拆闸门、收太死、清权重）。

### 72.7 门禁

| 位置 | 内容 |
|---|---|
| `dah/search/apis.py` | `_CJK_DOMINANT`、`_GENERIC_EN`、`_is_technical_token`；`route_engines` 补中文占比闸门 |
| `dah/search/__init__.py` | `CN_DOMINANT_CJK`、`CN_SEARCH_ENGINES`；第二条腿按语言切换 |
| `dah/search/hit.py` | `PRIOR` 补 15 个中文教育/试卷站 |
| `data/verify_cn_search.py` | 6 组检查 |
| `tests/test_cn_search_verify.py` | 9 条（含 3 条有牙） |
| `scripts/acceptance_v02.py` | 新增 `cn_search` 进 `hard_names`；`step_total` 52 → 53 |

### 72.8 诚实边界

- **上游索引质量仍是瓶颈**：「高考数学试卷 pdf」里 bing 只返回知乎闲聊与巴西论坛，
  `sxsy33.com` 这种无名站点也在列。我修的是"别让英文源捣乱"和"给真站点正确权重"，
  **修不了 Bing 中国索引本身的召回质量**。
- 中文引擎只有 `bing` + `360search` 两家可用（本机 SearXNG 里其他都是英文源）——
  百度/搜狗桌面版/360 网页版实测被封或 CAPTCHA，这是硬约束。
- 真试卷 PDF 往往在**需要登录/付费**的文库站（doc88 / book118 / 百度文库），
  本工具只给 URL 线索，**不会也不能**绕过登录去抓正文。
- 域名权重表是人工维护的：新出现的试卷站要手工加，否则仍是 0.35。
- `CN_DOMINANT_CJK=0.30` 是经验阈值：cjk 在 0.25~0.35 之间的查询（如「python 报错 怎么解决」）
  归哪条腿会有边界抖动，未做敏感性分析。
- 只验了"源选择与排序"，**没验**"抓到的页面正文里真有试卷"。

---

## 73. 采纳率 0.3%、工具银行与"边学边做"闭环（2026-11-29 第九十一轮）

### 73.1 先把"DSH 不用 DAH"变成数字

用户反复说「DSH 很多时候都不会调用这个工具组」。这句话不能靠感觉回答：
DSH 每次 tool call 都落在 `~/.dsh/sessions/<project>/<session>/session.v4.jsonl.zstd`
的 `tool/call` 记录里。`data/audit_dah_adoption.py` 把它们全部解压统计：

```
会话文件 175 个（可解析 152 个有 tool call）
总 tool call 46178 次，DAH 133 次，**采纳率 0.3%**
```

Top 工具：`pwsh` 19531、`edit` 9914、`read` 5847、`write` 3572、`grep` 1476。

进一步把 pwsh 命令按「DAH 能不能一次做完」分类（高置信才算可接管，宁可低估）：

```
命令行调用 19535 次：DAH 高置信可接管 3045 次（15.6%），中置信 2943 次，
必须自己跑 11120 次
  1668 [高] inline-python → dah code/text/data 一次做完，且没有 PS 引号地狱
   397 [高] sysinfo       → dah sys
   363 [高] http          → dah net
   304 [高] json          → dah data json
   276 [高] base64hex     → dah decode / dah file
   702 [中] dir-walk      → dah file list/search
  2241 [中] content-search → dah file search
```

结论：**问题不在"DAH 功能不够"，在"分发层"**——工具描述没有和模型当下意图同形的触发词、
没有"该用它"的强制触点、也没有任何反馈闭环。138 个会话 DAH 调用数为 0。
分类器刻意保守（一条命令里既装依赖又跑单行时按"必须自己跑"算），所以 15.6% 是下界。

### 73.2 工具银行：把"一次性自造工具"变成"下次能直接调的工具"

用户原话：「模型自己生成了什么临时工具希望把它记录下来作为可学习的项目，
然后构建全面的新工具」。这是此前**完全空白**的一块：其他 action 都是"一次做完一件事"，
没有"把做过的事变成能力"的那一环。

新增第 32 个 action `bank`（实现在 `dah/kit/bankops.py`），9 个子命令：
`list / show / save / run / note / candidates / promote / remove / stats`。

两类工具，**都靠"工具是数据"这一点做到免重启生效**：

| 类型 | 存什么 | 怎么执行 |
|---|---|---|
| `recipe` | 一条 `flow` 步骤链 + 参数契约 | 填参后交 `flowops.run()`（复用变量传递/失败即停/预算均分） |
| `script` | 一个已有 `.py` + 参数契约 | 按参数顺序拼 argv，走 `codeops.run_script()`（受白名单与工作目录约束） |

关键工程性质：DAH 是常驻 stdio 进程，**改 Python 源码要重启 DSH 才生效**；但工具存成
`data/toolbank/<name>.json`，每次调用按**目录指纹**（`dir.stat().st_mtime_ns` + 文件清单）
重载。所以 `bank save` 之后**下一次调用就能用**——这是它值得存在的主要理由。

三层防"攒垃圾"：
1. `save` 时校验参数契约：`${var}` 必须**要么**在 `params` 里声明、**要么**由上游步骤的
   `out` 产出，否则沉淀阶段就拒（不留到运行时炸）。
2. 新工具状态是 `draft`，**不参与自动匹配**；`run` 成功 ≥1 次才能 `promote` 成 `stable`。
3. `note` 只记候选（按文件内容 sha 去重计数），不复制不执行；DAH 只**提醒**
   （`dispatch` 尾部一行「可沉淀成工具」，≈30 token），由模型决定要不要沉淀。

踩到的两个真 bug（都已修）：
- `${r.conclusion}` 里 `r` 是上游 `out` 导出的名字，却被当成"缺参数"→ 每个正常配方都被拒。
  修法：`_substitute` 加 `deferred` 集合，`out` 名字原样保留且不记 missing。
- `run` 一开始直接吐 flow 的「2 步全部完成」——对工具调用者等于没结果。
  修法：结论改成**末步结论**，每步结论降级为证据行。

### 73.3 "边学边做"缺的那一环：巩固

此前记忆四层都在（`experience.py` 的 L0/L1/L2、`experag.py` 的 FTS5、`reflection.py` 的
Lesson、`context/` 的账本），`learn` 也有 capture/search/index/govern/prune。
缺的是**没人定期整理**，以及**整理动作本身没人盯**。

新增 `learn maintain`：一次调用做完「治理 → 裁剪 → 重建索引 → 报告」，**默认只预演**。

写这一层时实测出一个真缺陷：**`experag.rebuild()` 是有损的**。

```
capture 0 → recorded 1, indexed 2
capture 1 → recorded 1, indexed 3
before: 5 条 {'experience': 5}
rebuild: docs 3
after : 3 条 {'experience': 3}
LOSSY
```

2 次 capture 产生 5 条文档，重建后只剩 3 条——有些文档不可从
`ExperienceStore`/`LessonStore` 复现。所以：
- `maintain` 的**预演连索引都不重建**（否则"预演"自己就删了数据，那叫假预演）；
- `learn index` 的文档承诺「可从经验库重建」**不完全成立**，属于待修缺陷（未在本轮修）。

### 73.4 契约成本：加第 32 个 action 要付 token

项目原有契约是「31 个 action、schema 恒定 399 tokens、新能力做成已有 action 的子命令
（常驻成本 0）」。加 `bank` 会把 schema 顶到 401 tokens，违反预算测试。

处理方式：**保留 `bank`（发现性重要），把描述里的冗余字砍掉来付这笔账**——
去掉「（零云/单块）」「做不了再自己造工具；」等填充词，同时保住测试要求的全部触发词
（交付/报错/设计/经验/代码/文件/文本/数据/网络/系统/时间/图片/文档/存储/报告/多步）
和判据（优先/自己造工具/自动路由/dah_help/单块），`→` 仍恰好 4 个。

结果：`json.dumps(tool_specs())` = 1142 字符 / **399 tokens**（预算 1400 字符 / 400 tokens）。
同步更新了 8 处契约测试（31→32）与 2 份家族清单（11→12）。

### 73.5 验证

```
python data/verify_toolbank.py          → RESULT: PASS 16/16，exit 0
pytest tests/test_toolbank.py           → 17 passed（含 4 条带牙）
pytest tests/test_learn_maintain.py     → 5 passed（含 2 条带牙）
pytest -k "toolgroup or kit_contract or dsh_adoption or prompt_budget"
                                        → 484 passed
python data/gen_dispatch_doc.py --check  → exit 0
验收链新增 toolbank 一项（53 → 54 步，进 hard_names）
```

带牙做法：把对应实现改坏，断言**模型看到的输出真的变了**。
- 去掉 `deferred`（不认 `out` 名字）→ 正常配方必须被误拒
- 去掉 `match()` 的 stable 门槛 → draft 必须被自动匹配
- 把目录指纹换成常量 → 新工具必须看不见
- 把 `dry_run=not apply` 写成 `dry_run=False` → 预演必须真删（用探针盯参数，不看措辞）

### 73.6 诚实边界

- **采纳率 0.3% 这一轮没有变**：加 `bank` 只是补上了缺的能力和提醒钩子，
  真正提升采纳率要靠"提示面"改造（工具描述/技能/AGENTS.md），本轮只改了描述与文档，
  **未做 A/B 度量**——DSH 需要重启才加载新描述，重启后才有对照。
- `bank` 的自动匹配是**关键词命中**（≥2 个词），和 action 路由同一个天花板：
  同义改写（"把刚才那段处理记下来"）不一定命中，需要 `name` 显式指定兜底。
- `recipe` 只支持 `${arg}` 单层替换；参数值本身含 `$` 变量写法时会与 flow 语法撞车
  （结果里有提示，不会静默出错）。
- `script` 类工具**不会**获得额外权限：仍在 CWD/DATA_DIR/workspace 约束内，
  `resolve_in_root` 以脚本所在目录为根，防止变成绕过工作目录的后门。
- `learn maintain` 的 `apply` 会真删（治理 + 裁剪 + 有损重建），只做了"默认预演"这一层防护，
  **没有**备份/回滚。真跑之前请先看预演数字。
- 170 万 token 的会话统计只覆盖本机 `~/.dsh`，别的机器/别的 profile 不在内。

---

## 74. 搜索相关性：判据先错了两轮，基线才落到 71.4%（2026-11-29 第九十一轮，并行子任务）

用户原话：「搜索到无用内容」。这次先把**判据**建起来，再动排序——这一步顺序错了后面全是噪声。

### 74.1 判据（全确定性，不用 LLM 打分）

28 条查询 = 7 类意图 × 4 条（中文 2 + 英文 2）：事实查证、技术排障、官方文档、学术论文、
生活教育、时效新闻、代码包。打分 = 概念组覆盖率 + `degrade.junk_ratio` + `hit.PRIOR`。
两段式：`capture` 联网抓一次存池，`score` 离线反复评（同一批料只换排序代码，避免上游抖动）。

**判据自己错了两轮**：第一版跑出 57.1%，逐条复核发现 3 条是 `isalnum()` 把汉字当字母
（`Vue3` 里 `3` 后面直接接汉字不算词边界）、2 条概念组要求了没区分度的词（`salt`/`标准`）、
1 条过严（要求 RFC 标题必须含 `header`）。修完基线才变 71.4%。
**没这一步，后面的"改善"全是判据噪声**——这条已写进脚本 docstring。

### 74.2 基线 → 修后

同一批候选池上只换排序代码，基线两次抓取完全一致（否则差异可能只是上游抖动）：

| 料 | 改动前 | 改动后 | 平均 P@5 |
|---|---|---|---|
| 第 1 批（1574 候选） | 20/28 = 71.4% | 25/28 = **89.3%** | 0.58 → 0.69 |
| 第 2 批（1534 候选，`--no-cache` 全新抓） | 20/28 = 71.4% | 24/28 = **85.7%** | 0.57 → 0.67 |

按意图（第 1 批）：技术排障 2/4→4/4、官方文档 3/4→4/4、学术 3/4→4/4、事实查证 3/4→4/4；
中文 13/14 → **14/14**，英文 7/14 → **11/14**。

### 74.3 逐项消融（谁在起作用）

| 关掉的机制 | 准确率 | 贡献 |
|---|---|---|
| 定位词惩罚 `RARE_MISS_PENALTY=0.55` | 21/28 = 75.0% | **+4（主力）** |
| 同页变体衰减 `VARIANT_DECAY=0.82` | 24/28 = 85.7% | +1 |
| 4 位以上纯数字当实词 | 24/28 = 85.7% | +1 |
| 载体词（pdf/paper）压成通用词 | 24/28 = 85.7% | +1 |
| 锚点 df 下限 = 2 | 24/28 = 85.7% | +1 |
| 词边界修复（汉字不算字母） | 25/28 = 89.3% | **+0 准确率** |

词边界修复虽然 +0 通过率，但把 2 条中文查询的 `assess()` 覆盖率从 0.80/0.75 提到 1.00，
并让 `authority_hosts("Vue3 …")` 从空集变 `vuejs.org`（`Vue3` 这种最常见写法以前拿不到官方加权）
→ 报告里**不计为增益**，避免把"顺手修好的"算成"优化成果"。

### 74.4 诚实边界

- **3~4 条仍是上游召回不足**，改排序解决不了，脚本逐条标「池内相关 X/Y」：
  `openai latest model announcement`（1/43）、`github actions cache node version`（1/171）、
  `zstandard python stream_reader multi frame`（1/23，Bing 主路只回 2 条）。
- 判据是关键词级不是语义级，绝对值偏乐观，**只把差值当结论**；28 条 / 单机 / 单日，样本小。
- 上一轮 3 个中文修复（`CN_DOMINANT_CJK`、`CN_SEARCH_ENGINES`、`apis._CJK_DOMINANT`、
  15 个试卷站权重）**一行没动**，`test_cn_search_verify` 6 条 + 本轮 22 条 = 31 条全绿。

---

## 75. 抓取可靠性：诊断能力修好了，成功率没有可宣称的提升（2026-11-29 第九十一轮，并行子任务）

用户原话：「经常调用网站失败，或者无法爬取」。这次最重要的产出不是"抓得更多"，
而是**失败变成可诊断的**，以及两个真实性能病灶。

### 75.1 两个真实病灶（有硬数字）

- **2MB PDF 被当 HTML 解析**：旧路径把整个响应体读进来丢给 DOM 解析器，
  **92 秒 → 0.9 秒、0 字节**（`html_only` 入口守卫：content-type 不是 HTML/文本/JSON 就不读 body）。
- **空壳页谎报成功**：「加载中」这类骨架页以前算 `ok=true`，现在按 `visible_chars()` 判定为失败。

### 75.2 成功率：诚实地说没有显著提升

同一份 24 条 URL（9 类）、同一套严格判定（ok 且正文 ≥200 字）：
修前 18/24 = 75.0%（两次一致），修后 18/24 = 75.0% 与 19/24 = 79.2%（单轮受网络抖动主导）。

**受控 A/B 5 轮**（同一时刻旧/新网络层各打一次，后 3 轮交替顺序消除偏差）：
`16→18、16→18、18→18、17→18、18→18` → 新层 3 次更好、2 次持平、**0 次更差**。
所以"不劣于旧层"可信，"整体更高"不可宣称。

逐条真实变化：
- `soundonsound`：15.4s 超时 → 4.2s 快速 403（延迟 −73%，归因从 `other` 变 `blocked-4xx`）
- `raw.githubusercontent`：timeout → PASS
- `w3.org` PDF / `antares`：403 → 200（`via=ua-alt`，逐策略实测 3/3 可复现）

### 75.3 删掉的东西（比加上的更值得记）

实测无效就删，不留占位代码：
- **9 个第三方纯文本镜像全部不可用**（allorigins/codetabs 522、r.jina.ai/wayback/google-cache
  连接超时 WinError 10060、textance 403、12ft TLS 失败、whateverorigin 返回自家落地页）
  → 镜像兜底**没有写进代码**。
- **去 www / http↔https 互换 0/3**（还会造出 `www.docs.python.org` 被安全策略拒）→ 删除。
- **超时重试 0 救回却每次多花 6s** → 删除；网络层失败（dns/conn/timeout/tls）不再重试。
- **逐策略实测 6 个难抓站 × 5 条策略 = 0/6 命中** → 不再对这批站做无效尝试。

最终兜底链只剩三条：直连 → 换 Firefox UA（带 Referer）→ 移动端 UA；
受总时长预算约束 `max(2s, min(3s, timeout))`，403 秒回站多试、慢站一次收手。

### 75.4 结构化失败（这轮真正的价值）

失败时给 `reason`（18 个机器可读标签：`403` / `robots` / `js-only` / `timeout` / `empty-body` /
`tls` / `dns` / `paywall` / `redirect-loop` …）+ `next`（下一步该换什么招）+ `tried`（试过哪些策略）；
成功时给 `via` + `chars`。模型据此能判断"该换来源"而不是盲目重试。

一个刻意不猜的例子：zhihu 403 返回 650 字节拒绝页、**没有任何 WAF/验证码特征**，
所以如实归 `403` 而不是猜 `403-waf`。

### 75.5 诚实边界

- **修后平均耗时整体未见下降**（3250→4749 / 2697ms，受控 A/B 亦互有胜负）：逐条对比显示
  **只发一次请求的 URL 也慢了 2–4 倍**（`docs.python` 1586→3367、`pyworld` 1226→5691、
  `MDN` 2621→6743，均 `via=direct`）→ 是本时段网络环境变差，与改动无关。
  改动只在需要兜底的站上增加 0.4–4s。
- 仍未修：需真浏览器渲染的 SPA（notion/figma）、付费/登录墙（nytimes/economist）、
  被出口封锁的站（wayback/维基）——需浏览器引擎或代理，超出确定性兜底范围。
- UTF-16 真实站点没找到（实测 12 个中文站全是 UTF-8/GBK），编码样本用 GBK/GB18030 替代并已标注。
- `net.get` / `net.download` / `net.html` 三条真实路径都接了兜底链（`netops.py:776/865/906`）；
  `readpage.fetch_article` 的 `strategies` 默认 False 只是为了保住"禁用代理时只发一次请求"的旧契约。

## 76. 让 DSH 的 web_search/web_fetch 执行层直接走 DAH（2026-12-08 第九十三/九十四轮，用户直接要求）

用户要求两件事：①「让 DSH 首先调用，比如网页搜索先调 DAH 的搜索服务」；②「看看网页爬取/联网搜索能不能再优化，好像经常调用失败」。第 ②半被追认为**测量题**，不是优化题。

### 76.1 结构性发现：DSH 的 web 能力是可替换的 provider 接缝

从 `app.asar` 内源码核实（不是推测）：

| 包 | 角色 | 关键事实 |
|---|---|---|
| `@deepseek-ai/dsh-tool-web` | 注册模型可见的 `web_search`/`web_fetch` | **只做 schema/校验/格式化**，源码注释原文「never provider selection or network access」，一律经 `ctx.web` |
| `@deepseek-ai/dsh-web` | `ctx.web` 服务 | `registerSearchProvider`/`registerFetchProvider`；public Map `ctx.web.searchProviders`/`fetchProviders`；配置 `searchProvider`/`fetchProvider`（或 `DSH_WEB_SEARCH_PROVIDER`/`DSH_WEB_FETCH_PROVIDER`）pin 选中者 |
| `@deepseek-ai/dsh-base/cordis.patch.yml` L467-490 | 默认插件行 | `id: web`(searchProvider=deepseek-official, fetchProvider=http)、`web-search-deepseek`、`web-fetch-http`、`tool-web` |

推论：**换 provider 就能把执行层换成 DAH，且模型看到的工具名/参数/输出格式一字不变**。这是唯一「保证」走 DAH 的办法；改工具描述只能「建议模型」（前一轮实测采纳率 0.3%）。

用户 patch `~/.dsh/cordis.patch.yml` 在 base 之后应用，**按 id 覆盖整行 config（不 merge）**；`# opencode-console:start/end` 之间会被 `npx @opencode/console setup` 覆盖，自定义块必须写在其后。

### 76.2 一个会直接炸掉加载的坑：`Config` 导出必须是 Standard Schema

第一版插件导出了「可调用 schema」当 `Config`。查 `@deepseek-ai/cordis/lib/index.js` 的 `resolveConfig()`：

```js
function resolveConfig(runtime, config) {
  if (!runtime.Config) return config;                             // 没导出 → 原样透传
  const result = runtime.Config["~standard"].validate(config);    // 导出就必须实现这个接口
  if ("then" in result) throw new TypeError(...);
  if (result.issues) throw new ValidationError(result.issues);
  else return result.value;
}
```

导出 `Config` 但缺 `["~standard"]` → `undefined.validate()` 抛 TypeError → **插件加载失败** → `web` 行 pin 的 `dah` 找不到 → `WEB_PROVIDER_CONFIGURED_MISSING` → **两个 web 工具全废**。改为不导出 Config（与同机唯一验证过的先例 `opencode-console/cli/dsh-plugin.js` 一致：它只导出 `{apply, handlers, inject, install, name}`），配置归一化放 `apply()` 内。**这个判断的价值在于：错的形状平时不报错，只在重启时一次性炸掉，且症状（web 工具消失）与原因（Config 形状）距离极远。**

### 76.3 抓取失败率实测：44 条真实 URL

内置 `dsh-web-fetch-http` 的三条硬规则（源码核实）：UA 固定 `deepseek-harness/0.0.1`；**拒绝跨域重定向**（`isSameOrigin` 不过就 `WEB_REDIRECT_BLOCKED`）；content-type 只收 `text/*`+json/xml。

| 指标 | 数值 |
|---|---|
| 内置 provider 失败率 | **19/44 = 43.2%** |
| 归因 `FAIL_REDIRECT` | 6（其中 **4 条只是同 host 的 `http→https`**，host 一字不差） |
| 归因 `FAIL_CONTENT` | 4（PDF/zip/二进制报「不支持」） |
| 归因 `FAIL_OTHER` | 10（连接 2 / 超时 2 / 403-WAF 4 / 404 1 / 521 1） |
| **三条规则直接造成（可救）** | **9 条 = 失败的 47.4%、全集的 20.5%** |
| DAH 同集合成功率 | **27/44 = 61.4%**（另 1 条 ok 但正文仅 56 字符，单列） |

**反直觉结论（推翻我们自己的假设）**：`FAIL_UA = 0`。给内置工具换 Chrome UA，本集合**一条都救不回来**——4 条 403（Stack Overflow/百度百科/知乎问题页与专栏页）换 UA 后依然 403，是 WAF/IP 层封禁。唯一被 UA 救活的是 `download.csdn.net`（521→200），但 521 不在判定集合里，按规则如实记 FAIL_OTHER。**所以 DAH 的优势不在「换 UA 兜底」这个我们之前一直以为的点上，而在「跟随重定向（尤其同 host 协议升级）+ 结构化失败原因能接着救」。**

这条直接导致修正 `~/.dsh/AGENTS.md` §2.0：原先写的「UA 固定 → 大量站点按爬虫 403」是**错的**，已改成实测口径。

### 76.4 DAH 侧新增（供 provider 使用）

- `dah/serve.py`：本机 HTTP 分发服务，`GET /health` + `POST /dispatch`（`x-dah-token`，token 在 `data/serve_token.txt`），只监听 127.0.0.1，序列化 `default=str` 且**永不因序列化失败返 500**。
- `net sub=search` 支持 `queries`（≤4）：`ThreadPoolExecutor` 并发、round-robin 去重合并、`data.per_query=[{query,results,elapsed_ms,errors}]`、`limit` 是总上限。**独立验证并发是真的**：两组测量「墙钟/Σ各组」= 0.42、0.45（串行应 ≈1.0）。单 query 走老路径、无 `per_query`（零回归）。
- `net sub=html` 支持 `full=true`：`data.text` 不再切 3000，上限 200_000 并置 `data.truncated`。实测同一页默认 3000 字 / full 44,739 字。
- 搜索延迟分布（6 组真实 query）：min 837ms / 中位 6272ms / max 8517ms，**无一条 ≥20s** → provider 25s 超时有 3 倍余量。
- 另外发现 DAH 搜索有缓存：同一 query 重复调用 9~26ms（冷启动 2~6s）。

### 76.5 修的 Windows 缺陷

`SO_REUSEADDR` 在 Windows 上的语义与 POSIX 不同：`allow_reuse_address=True` 时**第二个进程能 bind 同一端口**，导致两个 serve 同时 listen、请求被随机分发、pid 文件被覆写成错的那个、`--stop` 停不掉真正的实例。已改用 `SO_EXCLUSIVEADDRUSE` 并在测试里守住（第二实例必须 bind 失败）。

### 76.6 验收（全部本人复跑，不是转述子任务）

```
全量 pytest       3073 passed / 3 skipped / 1 xpassed, exit 0
  （过程中 1 failed = docs/DAH_DISPATCH.md 过期，重生成后 3 passed）
T1 的 354 条       354 passed, exit 0
/serve 独立验收    7/7 PASS：中文 search 200/6 条/1618ms、html chars=156 via=direct、
                   错 token 401、无 token 401、坏 JSON 400、未知 action 200+payload.ok=false
多查询/full 验收    10/10 PASS：per_query=3、URL 去重 9/9、单 query 无 per_query、
                   full 44,739 vs 默认 3,000、truncated 字段在
插件 selftest      8/8 PASS, exit 0（对真实 serve.py 跑，非 stub）
插件模块形状        import 后 keys=["apply","inject","internals","name"]，Config 已消失
enable 幂等         连跑两次同 hash 02822921…
rollback 验证       副本启用 02822921… → disable → BAC1F319…（= 原始字节级还原）
cordis 结构校验     违规行 0、dah-web:start 出现 1 次、opencode 块 2 个标记完好
```

### 76.7 未验证 / 局限（别当结论用）

- **没有重启 DSH**，所以「插件真的被 cordis 加载」「`web_search` 真的走 DAH」**尚未端到端验证**。配置已 apply，下次重启生效。
- 44 条 URL 是**单次测量**；A/B/C 只跑 1 轮，D 跑 3 轮（26/44 与 27/44 摆动，且个别条目结果会翻转，如 rfc9110 一轮 446,098 字符一轮 `empty-body`）→ 网络抖动对个别条目有决定性影响。
- 内置侧判定是**按源码三条规则推导**，不是真的执行 `dsh-web-fetch-http`；若它有未复刻的分支，失败集合可能不完全一致。
- 用户抱怨里的「**搜索到无用内容**」属于 `web_search` 质量，本轮**未测量**（只测了 fetch）。
- DAH 的 fetch 在二进制/PDF 上同样拒收（`binary-not-html`），所以 FAIL_CONTENT 那 4 条**两边都救不了**，不是「内置不如 DAH」。
- `web_fetch` 走 DAH 时 PDF 分支实测 **12.2s**（`sub=html` 失败后再 `sub=get`，两次往返），偏慢。

## 77. 「联网工具总是连接失败」的真因：SearXNG 没在跑（2026-12-12 第九十五轮，用户直接反馈）

用户原话：「这个 DAH 的联网工具总是连接失败，你看一下怎么回事？**每次第一次调用的时候总是失败**」。

### 77.1 结论先行

**不是 DAH 的问题，是它依赖的本地 SearXNG 没在跑。** DAH 的搜索默认打
`http://127.0.0.1:8888/search`（`DAH_SEARCH_URL` 可覆盖），而 8888 当时无人监听。

因果链（每一步都有日志/实测）：

1. SearXNG 停了 → DAH 的 `searx.general` / `searx.tech` 两条腿全部 `WinError 10061 积极拒绝`；
2. 搜索整池退化成只剩直连引擎（`mwmbl`/`crossref`/`gh`/`hn`），实测 `web: 0`、试卷类查询只剩 2 条；
3. 部分查询 0 结果 → `payload.ok=false` → `dah-web` provider 回退；
4. 回退目标是 DSH 的 `local-searxng`，它默认连 **`127.0.0.1:8080`**——而 8080 上跑的是
   **`everything.exe`（文件搜索工具）**，返回 404；
5. 两条路都断 → 用户看到「连接失败」。

「每次第一次调用总是失败」也由此解释：第一次调用走 DAH（必挂）→ 回退也挂；
而 `dah.serve` 冷启动实测只要 **392ms**，所以**不是**启动超时问题（这个假设先被提出、
被实测否定，记录下来防止下次又往那边想）。

### 77.2 现场证据

```
/health 8093          连接失败（serve 未运行，pid 文件陈旧 22824）
web_provider.log      spawn ok pid=22824 → 3s 后 search fallback:
                      reason="dah: net sub=search 失败 | 联网检索无结果
                      （searx.general: URLError WinError 10061 …；searx.tech: 同）"
                      to="local-searxng"
端口扫描              8888 无监听；8080 被 everything.exe 占用
searx.probe()         {"ok": false, "reachable": false, "error": "TimeoutError: timed out"}
/search?format=json   HTTP 200 / 18304 字节 / engine="bing"     ← 起起来后立刻正常
```

### 77.3 为什么它会停

SearXNG 是**外部进程**，绑在启动它的进程树上：实测把它拉起来后杀掉那个 shell，它跟着死。
机器重启也不会自启（`Get-ScheduledTask` 里没有任何 searx/dah 任务）。
所以「用一阵子就变差」会反复发生。

### 77.4 修复（三层，全部实测）

**① 让 DAH 自愈**（`dah/search/searx.py` 新增 `ensure_running()` + `looks_down()`）

搜索时若判定 SearXNG「连不上」（只认 10061/ECONNREFUSED/积极拒绝，**不认超时**——超时可能是慢不是死），
就**后台拉起一次**（`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`，脱离父进程树），
本次搜索继续用直连引擎，不阻塞（等它 ready 会把一次搜索拖到 40s+）。
去抖 `AUTOSTART_DEBOUNCE_S=600`：10 分钟内不重复堆进程。启动脚本可用 `DAH_SEARX_START` 覆盖，
默认 `<slm2-root>\scripts\searxng\start-searxng.cmd`。
**自愈自身失败不许拖垮搜索**——调用点包了 try/except（这条是被自己写的测试抓出来的）。

实测（杀进程 → 连搜三次）：

```
第1次  SearXNG 已杀 → searx_autostart={"started":true,"pid":20268}
       本次仍返回 6 条（crossref/ghrepos/hn/mwmbl），2669ms —— 不失败
第2次  立刻再搜 → {"started":false,"reason":"debounced","since_s":2.9} —— 不堆进程
第3次  2 秒后 → 引擎面恢复 360search/bing/mdn/microsoft learn/mwmbl
```

**② 修 `probe()` 的假话**：默认超时 1.5s → **6.0s**。
SearXNG 冷启动后首查要预热引擎（实测 2~8s），1.5s 会把已经 `healthz: OK` 的实例报成
`reachable: false`——**本轮排障时它就这样把判断带偏了一次**。探针宁可慢，不能说假话。

**③ 补观测盲区**：插件拉起 serve 原来是 `stdio: "ignore"`，服务静默死掉时**完全查不出死因**
（本次排障就被这点卡住：14:28 拉起、15:05 已不在，零 stderr）。现在把子进程 stdout/stderr
追加到 `data/serve_stderr.log`，并监听 `exit` 事件把退出码写进 `web_provider.log`。
**能查的死比查不出的活更值钱。**

### 77.5 验收

```
自愈端到端（杀→降级→自愈→恢复）        3 步全对，见 77.4
tests/test_searx_selfheal.py            14 passed（新增）
  变异检查 3/3 被抓住（去掉自愈调用 / looks_down 放宽成恒 True / probe 超时改回 1.5）
搜索相关测试                            470 passed
E2E 走 serve HTTP（插件真实路径）        6/6 PASS
  search 277ms、engines 含 360search/bing/mdn/microsoft learn、
  fetch 45,166 字符 via=direct、multiquery 2 组 8 条去重 8
插件 selftest                           8/8 PASS（本次真的走了 spawn 全链路）
全量 pytest                             3084 passed / 3 failed → 见下
```

**全量那 3 个失败全部查清，都不是回归**：
- `test_toolbank::test_teeth_literal_placeholder_would_run_the_wrong_thing` —— **真缺陷，已修**：
  它断言 `"42" not in text`，而响应里带一行 `log：data/toolgroup_logs/…-153103-542-bank.json`，
  文件名里的 `542` 含子串 `42` → 假失败。加了 `_answer_text()` 先剔掉 `log：` 元数据行
  （牙要咬的是**答案**里的错值，不是日志文件名）。全仓扫过，只此一处这种脆弱断言。
- `test_gateway::test_unknown_path_returns_404_json` 与 `test_serve::test_token_prefix_401`
  —— 全量负载下的瞬时 TCP 复位（`ConnectionAbortedError`），隔离跑必过；
  两个文件都是 `port=0` 随机端口，已确认**不是**被常驻 8093 抢端口。

### 77.6 顺带发现（未改，留作记录）

- DSH 的 `local-searxng` provider（来自 profile bundle `local-search-web`）默认连
  **8080**，而本机 8080 是 `everything.exe`。它读 `LOCAL_SEARCH_URL` 环境变量可覆盖到 8888。
  没改是因为：`dah` provider 现在会自愈，回退路径很少用；且改环境变量要重启 DSH 才生效。
- 网络对部分站点波动很大：`www.python.org` 同一分钟内 10.8s（且失败）→ 2.0s（200，6502 字符）；
  `docs.python.org` 1.9s ↔ 14.9s ↔ 22.6s。**这类"慢/偶发失败"换任何客户端都一样**，
  与内置 provider 无关，不能算作 DAH 的缺陷。


## 78. 日志里的 `<omitted N chars>` 必须可回溯（2026-12-27，用户直接反馈 zaxiang 会话）

### 78.1 事故：模型被「完整内容见 log」的谎话带进推理死循环

用户在 zaxiang 项目会话「研究 RuIC-dsh-purge 并部署到 DSH」（`session-1ee03f30…`）里发现
AI 的思考过程异常，最后手动中断。复盘时间线：

1. `net html` 抓 GitHub 仓库页成功：结果说「正文：32455 字符」「另有 525 行已省略，
   **完整内容见 log** 或加大 budget_tokens」并给出 `log：` 路径。
2. 模型照做，读该 log 的 `data.text` → 只拿到 21 个字符：`<omitted 33124 chars>`。
   因为 `_reduce_data` 把任何 json 长度 > 8000 的单值无条件替换成占位——**全量文本没有任何落盘处**。
3. 模型对不上账（`chars=32455` vs `text` 21 字符），于是把占位存进临时文件、grep、read、
   反复翻 log；每次拿回来的都是同一句占位。它的推理链开始「幻觉」出不存在的工具调用和
   一条用户消息「普通」，滚成 66k 字符的自证循环，最后 `turn/end aborted user`。

**根因不是模型笨**：是工具自己说「完整内容见 log」，而 log 里的「完整内容」是不可恢复的死占位；
模型越认真越会掉进去。§20 表格里那句「`_write_log` 本来就诚实，不动」是错判——它只保证
「说了自己省略了」，没保证「说了去哪拿」。

### 78.2 修法：占位必须带 full 路径，或者根本别进占位

改 `dah/toolgroup.py`：

- `_reduce_data(data, directory, stem)`：单值 > `DATA_OMIT_CHARS`（8000，原魔法数字提为常量）时，
  先把**全量**写到 `<LOG_DIR>/raw/<stamp>-<key>.txt|json`（str 用 .txt，其余 JSON），
  占位改为 `<omitted N chars; full content: <sidecar 绝对路径>>`。
  sidecar 写失败才退回 `<omitted N chars>`（不假装）。
- 整条日志 > `LOG_MAX_CHARS`（200k）时：`_spill_full_record` 把**未裁剪**的 data 写
  `raw/<stamp>-<action>.full.json`，主日志的 `data` 占位带 `full record: <路径>`。
- `_cleanup_logs(directory, keep, pattern)` 支持 pattern；raw/ 随日志轮转（`LOG_KEEP*2`）。
  顺带修了一个真 bug：`_write_log` 原来调 `_cleanup_logs(directory)` 依赖默认参数 `keep=LOG_KEEP`，
  默认值在 **def 时**绑定，monkeypatch 改 `LOG_KEEP` 不生效 → 现显式传 `keep=LOG_KEEP`。

### 78.3 验证

- 新增 4 条回归测试（`tests/test_toolgroup.py` 末节）：
  `test_reduce_data_spills_oversized_field_to_raw` / `test_write_log_keeps_full_text_recoverable` /
  `test_write_log_spills_full_record_when_log_too_large` / `test_raw_sidecars_are_pruned_with_logs`。
- `tests/test_toolgroup.py` 全量：**68 passed**（`<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_toolgroup.py`）。
- 进程内实抓（非 MCP 常驻旧进程）：`net html` 抓 `github.com/rainbow060719/dsh-purge` →
  `data.chars=32455`，`data.text="<omitted 33124 chars; full content: …\raw\…-text.txt>"`，
  raw 文件存在、读回 32455 字符正文。与事故现场同一 URL、同一数字，可对照。
- 生效条件：DAH 是常驻 stdio MCP 进程，**需重启 DSH** 才加载新代码（同 §10 纪律）；进程内验证
  已通过，不依赖旧进程。
