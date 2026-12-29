# 交付说明与验收证据（DELIVERY v0.4.1）

> 本文是 `<repo-root>` 的验收索引：做了什么、怎么验证、边界在哪、下一步是什么。
> 数据截至 2026-11-18 23:35（本机，全本地零 API）。

## 1. 交付内容

| 目录/文件 | 作用 |
|---|---|
| [dah/](../dah/) | 系统源码（核心 11 模块 + context/patterns/reason/bigproject/bridge/mcp 六个包 + think/reflection） |
| [dah/reason/](../dah/reason/) | 确定性推理引擎：证据图/规则前向链/溯因/最小诊断集/探针/决策/规格评审/FMEA + 思考转写 |
| [dah/think.py](../dah/think.py) | 思考流：Thought/ThoughtTrace（JSONL 追加、render、from_file、summary） |
| [dah/reflection.py](../dah/reflection.py) | 反思学习：LessonStore（签名去重/hits/治理）+ extract_lesson + probe 检查项 |
| [dah/bigproject/](../dah/bigproject/) | 大项目：状态机断点续传/影响面/规模规划/合成压测/确定性重构 |
| [dah/bridge/](../dah/bridge/) | MCP client：slm(RAG/联网) · pc(屏幕/键鼠/视觉) · guard(门禁) + design/visual |
| [dah/gateway/](../dah/gateway/) | OpenAI 兼容 gateway：/v1/models、/v1/chat/completions、SSE（思考 + 正文），把 DAH 注册成 DSH「模型」 |
| [dah/mcp_server.py](../dah/mcp_server.py) + [dah/mcp/](../dah/mcp/) | MCP server（23 工具，供 DSH 调用） |
| [tests/](../tests/) | 712 个测试（单测 + 三项目真实门禁 e2e + MCP 真子进程 + 真实 sidecar + 模型模式） |
| [scripts/install_mcp.py](../scripts/install_mcp.py) | 幂等安装 DAH MCP 到 DSH profile（备份/回滚/检查） |
| [scripts/install_model.py](../scripts/install_model.py) | 幂等安装 DAH provider 到 DSH profile（--check/--install/--remove，字节级回滚） |
| [scripts/e2e_model.py](../scripts/e2e_model.py) | DSH 官方 headless CLI 真实端到端（选中 dah-core → 流式思考/答案 → 硬断言） |
| [scripts/acceptance_v02.py](../scripts/acceptance_v02.py) | 一条命令真实验收（pytest/MCP/安装/推理/大项目/新能力/模型模式/sidecar/demo） |
| [scripts/demo_reflection.py](../scripts/demo_reflection.py) | 反思经验真实回放（历史失败 → Lesson → probe 新旧工程对比） |
| [bench/](../bench/) | 意图用例 / 上下文保真 / 推理 / 大项目 / 模式基准 |
| [run.bat](../run.bat) | 一键入口（`demo`/`bench`/`accept`/`install-mcp`/`serve`/…） |
| [README.md](../README.md) / [ARCHITECTURE.md](../ARCHITECTURE.md) | 使用与架构 |
| [docs/REASONING.md](REASONING.md) / [docs/THINKING.md](THINKING.md) / [docs/REFLECTION.md](REFLECTION.md) / [docs/BIGPROJECT.md](BIGPROJECT.md) / [docs/BRIDGE.md](BRIDGE.md) / [docs/VISION.md](VISION.md) / [docs/DSH.md](DSH.md) | 子系统说明与实测 |
| [docs/BENCH.md](BENCH.md) | 全部基准与复现命令 |

模块与用户清单的映射：

| 清单模块 | 本系统实现 | 说明 |
|---|---|---|
| ① 意图门控 | `dah/intent.py` | 规则+结构信号，六维缺失检测，P95≈1.7ms |
| ② 澄清与规格确认 | `dah/clarify.py` + `dah/spec.py` | 模板库 + VoI 排序；SPEC.md 可被 guard 契约提取器解析 |
| ③ 工具调度与证据 | `dah/tools.py` + `dah/runner.py` + `dah/bridge/` | 11 内置工具 + 16 桥接工具（RAG/联网/计算机）+ design/visual；全部有回执与超时 |
| ④ 推理与根因 | `dah/reason/`（+ `diagnose.py` 快路径） | 证据图/规则链/溯因/最小诊断集/EIG 探针/决策敏感度；只做证据可达推理 |
| ⑤ 输出组装 | `dah/assemble.py` + `render_reasoning` | 模板+槽位+citation，`check_claims` 拒绝无证据断言 |
| ⑥ 经验记录/提炼 | `dah/experience.py` + `dah/reflection.py` | L0 轨迹 → L1/L2；v0.3 增加失败→修复→Lesson→probe 闭环 |
| ⑥' 思考过程 | `dah/think.py` + `reason/thoughts.py` | 真实决策步骤转写（8 步：证据/规则/假设/最小诊断集/探针/结论） |
| ⑦ 上下文管理 | `dah/context/` | 事实抽取 + JSONL 账本 + FTS5 + 分层预算打包（6x 压缩、召回 1.0） |
| ⑧ 评估与审计 | `dah/evaluate.py` + `.dah/` 落盘 | 基准 + 每项目状态/门禁/推理/影响面/思考流/报告/证据链 |
| 大项目门禁 | `dah/guard_bridge.py` + `dah/project.py` + `dah/bigproject/` | 契约/里程碑/cleanroom/归因/债务 + 续传/影响面/规模/重构 |
| 接 DSH | `dah/mcp_server.py` + `dah/mcp/` + `scripts/install_mcp.py` | 23 个 MCP 工具（mcp__dah__*），官方 SDK 与 DSH 实测通过 |
| 当模型用（v0.4） | `dah/gateway/` + `scripts/install_model.py` | DSH 模型选择器出现 DAH Core / DAH Core Brief；SSE 流式思考 + 确定性答案 |
| 当模型用 · 知识路由（v0.4.1） | `dah/gateway/knowledge.py` | 知识型问题 → 本地 RAG 证据（citation/摘录/位置）+ 可选联网线索；修复 title 误命中导致的「复读用户输入」 |
| 复用用户资产 | `dah/bridge/` | 通过 MCP 直接调 `<slm2-root>\sidecar` 的 slm/guard/pc；直读 DSH 设计插件离线数据 |

## 2. 验收命令与实测结果

```powershell
cd <repo-root>
<slm2-root>\.venv\Scripts\python.exe -m pytest -o addopts="" -q   # 712 passed in 188.37s
run.bat accept --full                                         # 全部 PASS（hard_ok=True）
run.bat bench                                                 # ok=true（perf/intent/context/reason/bigproject/bridge）
run.bat demo --cleanroom                                      # 3 项目 × 4 里程碑 + cleanroom 全过
<slm2-root>\.venv\Scripts\python.exe scripts\e2e_model.py          # DSH headless 真跑「DAH 当模型」（需 gateway 8092）
```

一条命令验收的真实输出（`data/bench/acceptance_v02.json`，2026-11-18）：

```
PASS pytest           712 passed in 188.37s
PASS mcp_server       23 tools 139ms
PASS installer
PASS bench_reason     {"reason.top1_accuracy": 1.0, "reason.analyze.p95": 2.9}
PASS bench_bigproject {"bigproject.pipeline.p95": 4.26, "bigproject.tasks": 53.0, "bigproject.layers": 4.0}
PASS bridge_live      passed=3（rag_status / web_search / window_list 真实调用）
PASS v03_features     think=8 steps; design=index.json
PASS v04_model        probe=ok; models=dah-core,dah-core-brief; e2e=True
PASS demo_cleanroom   （42.7s）
hard_ok=True
```

端到端证据：

- `data/demo/demo_result.json`（3 项目 cleanroom，13.4s/13.1s/11.9s）；
- 每项目 `.dah/{status.json,REPORT.md,gate_L*.json,spec_critique.json,reason_L*.json,state.json,thoughts.jsonl}`；
- 12 模块大项目：`data/projects/synth12v2/`（77 文件 / 4 里程碑 / 17.7s，success）；
- 第 3 类型 http-json-api + Web UI：`data/tmp_ui_fix/`（14 文件 / 4 里程碑 / 16.4s，`main.py --selftest` rc=0，
  生成项目 pytest 32 passed）；`data/tmp_ui_project/`（旧版对照）；
- 思考流：`data/tmp_think_demo/.dah/thoughts.jsonl`（13 步：规格评审→契约→计划→逐层生成/检查/门禁）；
- 反思回放：`python scripts/demo_reflection.py`（真实失败现场 → Lesson；旧工程 24 命中 / 新工程 0 命中）；
- 视觉评审：`data/demo/ui_demo.png`（修复前）与 `data/demo/ui_demo_fixed.png`（按 VLM 评审修复后），
  本机多模态评审结果写入 `docs/VISION.md`；
- 桥接证据：`data/bridge/pc-audit.jsonl`、`data/bridge/screenshots/*.png`、`data/bridge/cache/web/*.json`；
- MCP：官方 SDK 2.3.0 真子进程 23 工具；DSH 已挂载并真实调用 `mcp__dah__capability` / `mcp__dah__reason`；
- 模型模式（v0.4）：`scripts/e2e_model.py` 用 DSH 官方 headless CLI 真跑 → **exit 0 / 1.14s**，
  gateway 请求 0→2，`data/tmp_model_e2e/stdout.ndjson` 含 **7 步 thinking** 与失败归因正文
  （`import_error` / 后验 0.846 / 探针）；报告 `data/bench/model_e2e.json`（ok=true）；
- provider 安装：`scripts/install_model.py --check` 6/6 全绿；真实 profile 标记段 36-63 行；
  install→remove 在真实 profile 副本上 **sha256 字节一致**；8092 gateway `--probe` 全绿；
- 失败路径证据：`data/demo/unsupported-node/ws/.dah/REPORT.md`（不支持的 Node 项目 → failed + 原因 + 下一步，不伪造）。
- 模型模式修复回归（v0.4.1）：用真实 DSH 会话的 13,699 字系统提示回放 →
  普通提问 `route=default`（**不再复读用户输入**）；真实标题请求 → 标题 `你能干什么`；
  `[model changed: …]` / `Time sampled while preparing turn …` 注入被跳过；gateway 44 个测试全过；
  `data/gateway_requests.jsonl` #233–#238 可见 default/title/compact/failure/knowledge 六条真实记录；
- 知识路由（v0.4.1）：问「大项目完成能力失败点审计报告里有哪些内容？」→ 本地 RAG 3 条 T0 证据
  （citation/摘录/文件位置，0.36s）；问「Python 的 GIL 是什么？」→ 本地无相关证据 → 联网 2 条线索
  （标题/URL/摘要，标注 T3 未验证）；无关检索结果（如问 DFA 命中「docmap 确定性摘要」）被确定性过滤掉。

## 3. 与旧 LLM harness 的对比（用户已有资产中的基线）

旧 SLM Workstation 的延迟审计（`<old-slm-workstation>\docs\audits\latency-audit.md`、
`docs/LATENCY_BUDGET.md`）显示：21 次运行中**模型加载/切换占墙钟 54.6%**、
Agent 墙钟 P50 137.5s / P95 528s。本系统全链路无模型调用：
核心决策阶段（意图→规格→计划→生成）P95 均 <2ms，端到端耗时基本只剩真实编译/测试/venv 门禁
（单项目 12~13s，其中 cleanroom venv 占大头）。**"性能"的来源不是更快地推理，而是不做推理。**

## 4. 诚实边界（v0.4.1）

1. 确定性代码生成覆盖 3 类项目：`crud-cli`（json/csv）、`data-report`（CSV）、
   `http-json-api`（标准库 http.server + sqlite3 + Web UI；单实体单资源，无鉴权/分页/多实体）；
   其它项目进入 scaffold 模式：给契约/计划/门禁/归因/报告，但**明确 failed、不生成业务代码**；
2. 生成器是"单实体模板"：12 模块大项目验证的是**规划/门禁/续传/影响面/重构在规模上的正确性**，
   不是"12 个不同业务域自动生成"；多业务域需要多个 SPEC 分次交付；
3. 推理只做证据可达的推理：规则是人写的显式规则（6 类失败 + 规划风险），
   证据不足返回 unknown/低置信度 + 待验证项；新场景要加规则，不会"自动学会"；
4. **思考流不是自然语言自由推理**：它逐条回放真实决策步骤与数值（来源字段可查），
   不生成额外解释性文本；也不能像 LLM 那样"边想边说"地流式输出 token；
5. **反思只沉淀可验证证据**：Lesson 必须有真实错误签名 / 诊断 / 实际修复动作；没有证据就返回
   `insufficient_evidence` 不落库；probe 只做只读 regex 检查，且做自身包/精确模式防误报；
   不做在线训练/权重更新/向量索引；
6. **设计推荐是规则匹配基线**，不是审美评审；`design` 只提供配色/字体/版式/UX 约束，
   不能宣称"设计已评审通过"；视觉评审结论取决于本机多模态模型能力；
7. **视觉理解依赖本机 VLM**（llama.cpp 8082 + pc sidecar）：端点/模型不可用时 `ok=false+hint`，
   不调云端、不编造；pc sidecar 的 reasoning 模型 max_tokens 已调到 2048（否则 content 会被思考吃光）；
8. **DSH 插件接入有两种方式**：暴露为 MCP server 的（slm/guard/pc）可直接桥接；
   未暴露为 MCP 的插件工具只能由 DSH 模型编排，或由 DAH 直读其离线数据（如 ui-ux-pro-max）；
9. 桥接依赖本机 sidecar：slm（RAG/SearXNG）、pc（交互式桌面）、guard；不可用时明确 `ok=false+hint`；
   联网内容是 T3 线索，单源不下结论；
10. **模型模式下的 DAH 不是 LLM**：它只说 OpenAI 协议，回答来自确定性路由/模板；
    只覆盖失败归因/规格/计划/设计/经验/能力边界，通用闲聊与任意代码生成会明确说明边界；
    知识型问题（v0.4.1）只给**检索证据**（本地 RAG 摘录 + 出处；无本地证据时给联网线索并标 T3 未验证），
    不做语义归纳/常识推理；它不会自主调用 DSH 工具（工具模式请用 MCP + LLM 模型），
    也不做多轮语义理解（每轮只取最后一条真实用户消息）；
11. 未做：非 Python 技术栈、GUI、模型训练/外部服务、分布式并发门禁、多实体路由；
11. `deliverable_check`（slm sidecar 的 R9 工具）对本仓库是启发式误报（运行时数据文件名/预设路径/tmp 工作区），
    已用 `pytest`、真实 `--help`/pytest 子进程、guard cleanroom、`acceptance_v02.py` 独立验证替代。
12. 本轮未做但已留接口：模型模式的多轮上下文拼接（当前只看最后一条用户消息）、
    确定性 tool-calling 策略（让 DAH 模型也能驱动 DSH 工具）、把 gateway 打包成常驻服务（当前手动启动）；
    知识路由的中文联网检索质量受本机 SearXNG 影响（英文/术语查询更稳），检索不到时明确说「没查到」而不是编造。

## 5. 下一步（按收益排序）

1. **多业务域组合**：多蓝图/多 SPEC 组合成 monorepo（真正的 12 个不同业务模块自动交付）；
2. **外部项目跑门禁**：把真实项目（不生成、只验收）接入 `dah gate` + `dah big impact` 做增量质量门禁；
3. **经验治理闭环**：跑 N 个项目后启用 `promote/governance`，A/B 评估经验复用是否真的提升成功率；
4. **视觉闭环自动化**：把 `visual` 的 findings 按类别映射到模板修复动作（当前是人工看 VLM 结论后改模板）；
5. **模型模式增强**：多轮上下文/工具调用策略/常驻服务化（当前已完成“能被选中 + 思考流 + 确定性回答 + 真实 e2e”）；
6. **模式目录继续扩**：HTTP 多实体/分页/鉴权、SQLite CRUD、数据管道；
7. **意图用例扩到真实请求集**，复核 100% 自建用例的乐观偏差。
