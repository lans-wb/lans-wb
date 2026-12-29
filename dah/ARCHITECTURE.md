# DAH 架构说明

> 本文说明「为什么这样设计」以及确定性边界；接口级文档见各模块 docstring。

## 1. 问题定义

用户要求：不再依赖 LLM（尤其是外部 API）完成 Agent 工作，同时要：

1. **大项目交付能力**：多文件、可运行、有验收；
2. **性能**：本地运行快，不能把时间花在模型推理/加载上；
3. **上下文保真**：长会话/大项目的文本信息压缩后不能明显丢失。

结论：**把"完成"的定义从"模型说完成"换成"确定性门禁通过"，把"理解"从"模型猜"换成
"结构化澄清 + 规格确认书"，把"生成"从"自由创作"换成"已验证模式 + 蓝图参数化组合"。**

## 2. 分层与数据流

```
                         ┌──────────────────────────────┐
用户请求 ──▶ ①intent ──▶ │ 明确？                        │
                         │ 否 → ②clarify(VoI) → SpecDoc │──▶ SPEC.md（冻结）
                         │ 是 → SpecDoc                  │
                         └──────────────┬───────────────┘
                                        ▼
                          ③planner：契约/蓝图 → TaskCard DAG（按层=里程碑）
                                        ▼
              ┌─────────────────────────┴─────────────────────────┐
              ▼                                                   ▼
   ④runner + patterns（确定性生成）                    ⑤guard_bridge（独立验收）
   tools.py（文件/子进程/pytest/AST）                  contract/compile/import/pytest/entry
              └─────────────────────────┬─────────────────────────┘
                                        ▼ 失败
                              ⑥diagnose（归因→根因候选→有界修复）
                                        │
                     成功 ◀──────────────┴──────────────▶ 仍失败：如实失败 + 债务 + 下一步
                                        ▼
                     ⑦context（账本/FTS5/打包）  ⑧experience（L0→L1→L2+治理）
                                        ▼
                     ⑨assemble（模板+槽位，只引用证据）→ REPORT.md / CLI 输出
```

## 3. 每个模块的"确定性"保证

| 模块 | 确定性来源 | 关键约束 |
|---|---|---|
| intent | 关键词/句式/结构规则打分 | 同输入同输出；置信度来自证据信号，不装懂 |
| clarify/spec | 模板库 + VoI 公式 + 正则抽取 | 问题可解释；规格字段全部可执行 |
| planner | 契约文件 × 蓝图角色 → 固定规则 | 契约文件 100% 覆盖；DAG 分层可复现 |
| patterns | 预验证模板 + 蓝图参数 | 生成代码必须真实可跑，禁止 TODO 占位 |
| runner | 查表分派 | 工具调用有超时/回执；幂等 |
| guard_bridge | 复用 guard 的确定性检查 | 门禁失败不允许带病推进 |
| diagnose | 错误模式 → 归因规则 | 候选带证据与置信度；假设未验证要标注 |
| context | 正则抽取 + FTS5 + 优先级预算 | 关键事实 priority 0 永不丢；打包可复现 |
| experience | 轨迹证据 → 规则提炼 | L2 需 ≥2 条同型；低价值淘汰 |
| assemble | 模板 + 槽位 + citation | 禁止无证据断言；check_claims 可审计 |

## 4. 大项目交付的闭环（为什么能"交付"）

1. **契约冻结**：`SPEC.md` 里必须写清目录结构/公开接口/命令行/依赖/验收标准；
   guard 用 AST+正则提取成契约（含 sha256），静默偏离会被发现；
2. **计划即验收地图**：每个任务声明写入文件，契约文件必须被任务认领；
3. **分层门禁**：每完成一层就跑 compile/import/pytest/入口；失败隔离，禁止带病推进；
4. **归因修复**：失败不是"再来一次"，而是分类（compile/import/test/missing/…）后
   做有界、可解释的修复；修不好就如实报告；
5. **终验**：cleanroom 用一次性 venv（不继承业务依赖）跑测试与入口，防"本机能跑"；
6. **证据链**：`.dah/` 下落盘 gate 报告、任务回执、上下文包、诊断、状态与交付报告。

## 5. 上下文保真设计（针对"压缩后丢信息"）

- **事实单元化**：把对话/文档拆成 `ContextFact`（decision/constraint/param/path/number/open/fact），
  带 key/value/轮次/优先级/来源；
- **双存储**：JSONL 账本（追加、崩溃不丢）+ SQLite FTS5（trigram 中文子串检索）；
- **分层打包**：priority 0（硬约束/关键决策）必带 → 1 → 2 → 3；同层按新近度与查询相关度排序；
  超预算先丢低优先级，输出带 `[C1]` citation，可回溯原文；
- **保真基准**：`fidelity_bench` 合成 30 轮项目对话并埋关键事实，对比 naive 头/尾截断，
  用 key_fact_recall / number_recall / decision_recall 量化，目标 95%+。

## 6. 性能设计

- 全链路纯 Python，无模型加载/推理；核心阶段是正则/内存索引/小规模 AST；
- SQLite FTS5 替代向量检索（中文 trigram 子串），无 embedding 计算与网络；
- 阶段预算（`dah bench` 实测）：intent ≤5ms、blueprint 解析 ≤20ms、plan ≤30ms、
  codegen ≤100ms；端到端大头是 guard 的 compile/pytest 子进程与 cleanroom venv（一次性）；
- 所有基准有 target 与 ok 判定，回归会显式失败。

## 7. 能力边界（诚实声明）

**能**：结构化 SPEC 的 Python 多文件 CLI（crud-cli / data-report），生成 tests/README/run.bat，
并通过 guard 里程碑与 cleanroom 门禁；任意项目的契约/计划/门禁/归因/债务/影响面（scaffold）。

**不能**：无契约的任意业务系统；非 Python 栈；需要新算法/领域逻辑创新的实现；
GUI/模型训练/外部服务集成（v0）。遇到不支持时系统返回 `failed` + 明确原因，不伪造完成。

## 8. 与用户已有资产的关系

- `<slm2-root>\sidecar\guard_server`：作为验证后端直接复用（`GuardService`），不可用时内置降级门禁；
- `<slm2-root>\data\codebank`：已验证模式与项目经验，经 `slm_tools.codebank` 检索，作为生成器/经验层参考；
- `<slm2-root>\.venv`：运行环境；
- 旧 SLM Workstation（`<old-slm-workstation>`）：只借鉴其契约/门禁/失败归因/延迟预算的工程经验，
  不复制其 LLM 调用链。

## 9. v0.2 扩展：推理 / 大项目 / 桥接 / MCP

```
                         ┌───────────────────────── DSH / 任意 MCP 客户端
                         │  mcp__dah__*（23 tools，stdio JSON-RPC）
                         ▼
              dah/mcp_server.py + dah/mcp/{protocol,server_core}.py
                         │  （协议零依赖：initialize/tools/list/tools/call/ping/…)
                         ▼
   ┌──────────────── DAH 内核（纯本地，无 LLM） ────────────────┐
   │  intent → clarify → spec → plan → run → gate              │
   │                                │                          │
   │   reason/（推理）   bigproject/（大项目）   context/ exp/  │
   └────────────────────────────────┬──────────────────────────┘
                                    │ dah/bridge（MCP client，长连接复用）
                                    ▼
            slm_tools.server（RAG/联网/codebank）  guard_server  pc_server
```

| 新模块 | 确定性来源 | 关键约束 |
|---|---|---|
| `reason/` | 证据图 + 规则前向链（fixpoint≤32）+ log-odds 溯因 + 最小命中集 + EIG 探针 + 决策 TOPSIS/敏感度 | 只做证据可达推理；证据不足返回 unknown；render 不引入图外事实 |
| `bigproject/` | AST 符号索引 / 状态机 JSON / Kahn 分层 / 合成蓝图生成 | 状态原子写；漂移拒绝续传；重构歧义拒做；影响面为静态近似 |
| `bridge/` | MCP stdio JSON-RPC（`dah/mcp/protocol.py`）+ 确定性研究流水线 | sidecar 不可用返回 ok=false+hint；绝不伪造；pc 安全门/审计 |
| `mcp/` | 零依赖协议层 + 顺序执行的服务端 | stdout 只写协议帧；异常转 isError；长任务由客户端超时控制 |
| `project.py`（增强） | 状态机接线 + 规格评审 + 门禁深度归因 + 影响面 | resume 幂等/漂移拒绝；推理/影响面不可用只降级不阻塞交付 |

**四层验收观**（v0.2 起）：
1. **能跑**——单元/集成测试（本地纯 Python）；
2. **能交付**——guard 里程碑 + cleanroom 真门禁；
3. **能解释**——每次失败有证据链、最小诊断集、下一步探针（`.dah/reason_L*.json`）；
4. **能复用**——MCP 协议对外（DSH）与对内（slm/guard/pc），能力边界显式声明。

## 10. v0.3 扩展：思考 / 反思 / 设计 / 视觉

```
用户体验层
  dah think ─────────────── 把 reason/decision 的真实计算结果逐条展开（8 类步骤）
  dah run ───────────────── .dah/thoughts.jsonl（每个决策点追加一行，可回放）
  dah trace ─────────────── 回放某项目的思考流（审计/复盘）

学习层（确定性，无在线训练）
  门禁失败 → 诊断（category/candidates/evidence） → 确定性重生成修复 → 复验通过
        └→ reflection.extract_lesson（签名归一化/根因/真实修复动作/适用角色）
             └→ data/lessons.db（signature 去重 + hits 复用计数 + 生命周期治理）
                  └→ 下次项目：plan 阶段 recall（写入思考流） + 生成后 run_probes（确定性 regex 体检）

表达层
  design（直读 DSH 插件 dsh-ui-ux-pro-max 离线数据：88 风格/192 配色/74 字体对/119 UX 规则）
    └→ palette/fonts/layout/tokens → http-json-api 生成器产出 web/index.html + styles.css + app.js
  visual（pc 截图 → 本机 llama.cpp 多模态 → 结构化 findings）
    └→ 视觉评审 → 模板修复 → 重新生成/截图 → 复审（闭环，且无模型时显式失败）
```

| 新模块 | 确定性来源 | 关键约束 |
|---|---|---|
| `think.py` | 只做记录/渲染：`step()` 由调用方传入真实字段；seq/ts 连续；JSONL 追加写、flush 幂等 | 不做任何推断或补写；无 LLM 文本生成 |
| `reason/explain.py`（+thoughts.py） | 从 `ReasoningResult`/`DecisionResult` 字段直接转写 6 键步骤，detail 标注来源字段 | 数字必须来自结果字段；空证据不编造 |
| `reflection.py` | 归一化签名 + 根因 + 真实 fix_actions + probe（pathlib+re） | 只记录真实证据；probe 避免误报（自身包/精确模式）；只读检查 |
| `bridge/design.py` | 离线 JSON 关键词打分（中文→英文术语映射，平局按 No） | 数据缺失回退内置；不调 LLM；不宣称“设计已评审通过” |
| `bridge/visual.py` | 截图 → pc sidecar → 本地多模态端点；findings 用确定性启发式抽取 | 无 VLM 返回 ok=false+hint；不调云端；截图仅本机 |

**v0.3 验收观**（新增两层）：
5. **能解释“为什么”**——`think`/`thoughts.jsonl` 能看到每一步的输入、证据、判定与置信度；
6. **能学到东西**——失败经验变成结构化 Lesson + 下次的确定性检查项（`lesson probe`），且有命中计数。

边界：思考流是“真实决策步骤的回放”，不是自然语言自由推理；反思只沉淀可验证的失败→修复证据，
不做在线训练/权重更新；设计推荐是规则匹配基线；视觉理解依赖本机多模态模型，模型不可用时明确失败。

## 11. v0.4 扩展：模型模式（把 DAH 注册成 DSH 的「模型」）

```
DSH 模型选择器（llm-pi-ai provider: dah-core）
  → POST http://127.0.0.1:8092/v1/chat/completions   (OpenAI completions, stream=true)
      → gateway/server.py    ThreadingHTTPServer + 手写 chunked SSE
      → gateway/protocol.py  messages 归一（content 数组 / system-reminder 剥离 / runtime 注入跳过）
      → gateway/router.py    确定性路由：title/compact/knowledge/failure/spec/plan/design/lesson/capability/default
           ├─ failure  → dah.mcp.tools_reason.reason_bundle(mode="failure")
           ├─ spec/plan→ intent → clarify/build_spec → planner.plan_project
           ├─ design   → bridge.design.recommend + css_vars（离线库）
           ├─ lesson   → reflection.LessonStore.recall
           ├─ capability → project.capability_catalog
           └─ knowledge（v0.4.1）→ gateway/knowledge.py：
                bridge.slm.rag_search（本地 RAG，T0/T1/T2）
                → 确定性相关性过滤（中文最长子串≥4 / 英文术语覆盖）
                → 命中：证据+出处；未命中且允许联网：bridge.web.web_search（SearXNG，T3 线索）
      → SSE: delta.reasoning_content（reasoning_thoughts 真实步骤）
             → delta.content（模板+槽位组装）
             → finish_reason="stop" + usage → data: [DONE]
  ← DSH 会话/前端把思考折叠展示，正文作为回答
```

| 新模块 | 确定性来源 | 关键约束 |
|---|---|---|
| `gateway/protocol.py` | messages 归一 / 注入消息识别 / usage 字符估算 / SSE 编码 | 不猜测缺失内容；注入消息（system-reminder/runtime-context/skill-catalog/model-changed/time-sampled）不当作需求 |
| `gateway/router.py` | 规则路由 + 各引擎真实返回字段 + 中文模板组装 | 数字必须来自引擎字段；未知请求只给能力边界，不编造答案；title/compact 只认 DSH 专用短语（v0.4.1 修误命中） |
| `gateway/knowledge.py` | slm RAG 检索结果 + 确定性相关性过滤 + 证据摘录模板 | 不调 LLM、不改写语义；无关证据宁可丢弃；联网只给线索并标 T3；sidecar 超时/失败降级+冷却 |
| `gateway/server.py` | 标准 OpenAI 协议（models/chat.completions/health）+ JSONL 截断日志 | 只监听 127.0.0.1；线程安全；网关失败不影响其它模块 |
| `scripts/install_model.py` | 文本级插入 provider + 备份 + 字节级 remove + `--check` | 幂等；不重排用户 YAML；安装/回滚可逆 |

**v0.4 验收观**（新增一层）：

7. **能被当作模型选中**——DSH 官方 headless CLI 用 `agent-default-model=provider: dah-core` 真实跑完一轮
   （exit 0、流式思考 + 失败归因、gateway 请求数增加），不是“大概能接”。

**v0.4.1 修复观**（真实会话驱动）：

8. **不能复读用户输入**——用 DSH 真实会话的系统提示回放，普通提问必须走内容路由/能力边界，
   而不是 title 路由；标题请求必须从 `[{"seq":N,"text":"…"}]` 取人类消息派生标题。

边界：模型模式只回答确定性内核的能力范围（失败归因/规格/计划/设计/经验/能力边界），
知识型问题只给检索证据（本地 RAG 摘录 + 出处；无本地证据时给联网线索并标 T3 未验证），
不做语义归纳/开放域推理、任意代码生成，也不会自主调用 DSH 工具；它**不是 LLM**，
只是用 OpenAI 协议把确定性内核包装成可被模型选择器接受的端点。工具模式（MCP）与模型模式可共存。

## 12. v0.5–v0.6 扩展：工具组（token 优先的 2 工具入口）

```
DSH（工具表按需披露）
  → mcp__dah__dah   {action?, task, params, budget_tokens=600}
      → dah/toolgroup.py :: dispatch()
          ├─ classify(task)      关键词计分（强3/中2/弱1）+ _PRIORITY 决胜 → canonical action
          │                       路由失败/歧义 → _boost_lines() 补 ≤3 条相关上下文（ctxbuild.boost，不扫盘）
          ├─ HANDLERS[action]    20 个 _act_*（v0.5 的 16 个 + v0.6 的 code/calc/learn + v0.7 的 decode）
          │     ├─ 老 action      复用 dah/mcp_server.py 的 tool_*（import 即调用，不复制业务逻辑）
          │     ├─ code   → dah/codeops.py   map/read/explain/search/write/patch/test/run
          │     ├─ calc   → dah/calc.py      evaluate / evaluate_many（Decimal）
          │     ├─ decode → dah/forensic.py  sniff/decode_auto/xor/strings/archive/bin/pyc/png/pdf/jwt/TECHNIQUES
          │     ├─ learn  → dah/experag.py   capture/search/index/govern/prune（FTS5 trigram）
          │     └─ context sub=build|resume|boost → dah/ctxbuild.py
          ├─ _cross_hint()       显式 action 与文本强信号不一致 → 结果最前面加一行「提示：…」（只提示、不偷换 action）
          └─ deliver/verify/decode 成功 → _attach_capture()/_decode_capture() → experag.capture()（失败也记，是学习信号）
      → _payload() → _write_log() → _fit_text() → _append_call()
      → 单块文本 envelope（结论/关键/证据/下一步/log）＋ data/toolgroup_logs/*.json ＋ calls.jsonl
  → ToolgroupServer(MCPServer)._tool_result(data)   覆盖 server_core 钩子：data=None → 不带第二块 JSON
```

| 新模块 | 确定性来源 | 关键约束 |
|---|---|---|
| `toolgroup.py :: ACTIONS / HANDLERS` | 显式 action 表 + 别名表；handler 与 action 一一对应 | **20 个 action** 覆盖原 23 工具能力 + 解包解码；未知 action/缺参降级成 `fail` 文本，不抛协议错误 |
| `classify()` | 中英文关键词词典（强 3 / 中 2 / 弱 1）+ `_PRIORITY` 固定顺序决胜 | 同输入同路由；`score≤1` 且与第二名同分只给候选 + `action=` 写法 |
| `_fit_text()` | `est_tokens = cjk*1 + 非cjk/3.6` + 固定裁剪顺序 | 预算夹取 `[120,4000]`；先砍证据 → 再砍关键行 → 最后缩结论/下一步；`log` 行永保留 |
| `_write_log()` / `_append_call()` | 毫秒时间戳文件名 + 只保留最新 200 个 + JSONL 追加 | 单文件 ≤200k 字符；落盘失败降级 `log：（未落盘）`，不影响返回 |
| `ToolgroupServer` | 只覆盖 `MCPServer._tool_result`（`data=None`） | 协议层零改动；`--mode full` 仍返回两块，向后兼容 |
| `scripts/install_mcp.py --mode` | `SERVER_MODULES = {group→dah.toolgroup, full→dah.mcp_server}` | 只换 `-m` 模块行与标记段内内容；`--check` 报 `mode/module/expected_mode/mode_ok` |
| `dah/codeops.py`（v0.6） | AST + 文本检索 + 子进程（`shell=False` + 超时）+ 原子写 | `resolve_in_root` 拒绝逃逸；写改先备份 `.dah_backups` 再语法校验，失败回滚；`explain` 是结构解读不是语义理解 |
| `dah/calc.py`（v0.6） | 手写递归下降（expr→term→factor）+ `Decimal(prec=34)` + 白名单 | 只允许 `+ - * / // % **`、白名单函数与 `pi/e`；量级 1e-30~1e30、指数 ≤10,000；不抛异常，只回 `ok=false` |
| `dah/experag.py`（v0.6） | SQLite **FTS5 trigram**（bm25 转 score）+ 普通表 `experag_meta` | 参数化 SQL；≤2 字中文走 `LIKE` 兜底；`fts/like` 分数量纲不同；只索引结构化经验/教训，不索引模型输出 |
| `dah/ctxbuild.py`（v0.6） | 固定段序 + 预算裁剪（超预算按序丢段） | 结构化压缩**不新增事实**；丢段写 `dropped`；依赖缺失单段降级；`boost` 不扫盘 |
| `dah/forensic.py`（v0.7） | 魔数表 + 24 个确定性 codec + 束搜索（深度≤6，`score_text` 打分）+ 结构解析（zip/tar/PE/ELF/Mach-O/pyc/png/pdf/JWT）+ 熵/哈希/XOR 统计 | 纯标准库、零网络、**不执行被分析内容**；解压拒绝 `../`/绝对路径/符号链接/超限/压缩比>200；**不破解密码、不绕 DRM/授权**；加壳判断只是启发式（`packer` 空串=未识别）；PE/ELF 只静态解析、pyc 不反编译 |
| `dah/experag.py :: kind="technique"`（v0.7） | `upsert_many()` 单事务批量 upsert（幂等） | 40 条技巧以 `doc_id=tech-*` 落库；`learn sub=search kind=technique` 可检索；不校验技巧字段完整性（由 forensic 负责） |

**v0.5 验收观**（新增一层）：

9. **能省 token 又不掉任务覆盖**——schema 从 4,510 降到 **387 est tokens（-91.4%，20 action）**；11 个有等价工具的
   action 调用输出合计 **10,064 → 1,509 est tokens（-85.0%）**；紧凑 wire 口径省 **3,926 tokens（91.5%）**。
   v0.5 基线（对照）：16 action、33 任务 33/33、路由 31/31、单次中位 116 tokens、p50 2.8 ms
   （`data/bench/toolgroup.json`）；v0.6 实测：19/19、中位 110 tokens、路由 26/26、热态 p50 2.7–3.4 ms（三次实测范围）；
   v0.7 实测：20/20、中位 116.5 tokens、路由 31/31、热态 p50 3.2 ms。

**v0.6 验收观**（新增一层）：

10. **能读写代码、能算准、能积累经验**——`tests/test_toolgroup.py` 60、`test_toolgroup_v2.py` 77、`test_calc.py` 49、
    `test_codeops.py` 27、`test_ctxbuild.py` 36、`test_experag.py` 26；全量 **987 passed / 0 failed / 193.7 s**
    （`data/bench/junit_v2_final.xml`）；19 action 实测 **19/19**、输出中位 110 tokens、路由 **26/26**、
    热态 p50 **2.7–3.4 ms**（三次实测范围；`data/bench/toolgroup_v2.json`，快照 sha16 `c1a3ceaf`）。

**v0.7 验收观**（新增一层）：

11. **能解包/解码/取证，且不越权**——新增 `dah/forensic.py`（24 codec、14 子命令、40 条技巧库、
    PE/ELF/Mach-O/pyc/png/pdf/JWT 静态解析、熵/哈希/XOR 统计）；`tests/test_forensic.py` 50、
    `tests/test_decode_toolgroup.py` 80、`tests/test_experag.py` 32；全量 **1,123 passed / 0 failed / 264.7 s**
    （`data/bench/junit_v07_final.xml`）；20 action 实测 **20/20**、输出中位 **116.5 tokens**、路由 **31/31**、
    热态 p50 **3.2 ms**（`data/bench/toolgroup_v2.json`，快照 sha16 `6896ed78`）；
    解码专项 **63/63 = 1.0000**（`data/bench/forensic.json`）、触发专项 **46/46 = 100%**（`data/bench/trigger.json`）。
    边界：7z/RAR 只识别不解包、**不破解密码/不绕 DRM 与授权校验**、PE 加壳只是启发式（未见特征≠没加壳）、
    pyc 不反编译、PNG/PDF 只静态扫描、`decode_auto` 是启发式最可能链（深度 ≤6）、不执行被分析内容。

边界：v0.5 的 16 action 是对 `mcp_server` 的**外壳重构**（复用 `tool_*`，能力边界与 §7 一致）；
v0.6 的 `code`/`calc`/`learn`/`context build` 是**新能力域**，由 `codeops`/`calc`/`experag`/`ctxbuild` 承接，
各有独立边界（`explain` 只是 AST 结构解读、`calc` 不是符号运算、经验库只收结构化记录、上下文包不新增事实）；
v0.7 的 `decode` 是**新的只读分析域**（`forensic`），只做识别/解码/解包/取证，不做破解与执行，
加壳与编码链都是**线索**而非结论，详见 [docs/TOOLGROUP.md](docs/TOOLGROUP.md) §10。
单块输出会被预算裁剪，完整结构在 `log：` 指向的 JSON 里（不落盘时明确写 `（未落盘）`）；
`est_tokens` 是字符级估算（非真实分词器），同口径对比有效、绝对值有偏差；
极短结果（如 `recall`、`context(stats)`）因固定 header/结论/下一步/log 开销反而比 full 大，
所以"省 token"是**整体口径**的结论，不是逐调用承诺。

## 13. v1.0 扩展：kit 家族层（20 action → 31 action）

```
dah/kit/                      ← v1.0 新增的家族层（纯 stdlib 核心）
  spec.py       Spec / Sub / Registry —— 元数据单一事实来源（SSOT）
  __init__.py   FAMILY_MODULES(11) / REGISTRY / GROUP_LAYOUT → ACTIONS_EXT/HANDLERS_EXT/DOC_EXT/KEYWORDS_EXT/GROUPS_EXT
  safety.py     允许根 / 回收站 / 脱敏 / SSRF / MAX_* 上限 / 命令白名单
  proc.py       子进程封装（白名单+黑名单+超时+输出上限+ENV_ALLOW）
  optdep.py     可选依赖探测与降级（PIL / PyYAML / numpy / openpyxl / docx / pptx / matplotlib / lxml）
  result.py     R.ok / R.fail / R.table / 数字格式化
  <family>.py   fsops textops dataops netops sysinfo timeops mediaops docops storeops reportops flowops
```

**单一事实来源（为什么不再漂移）**：v0.7 的一个能力要在 `ACTIONS` / `ACTION_DOC` / `_KEYWORDS` / `HANDLERS` /
`HELP_GROUPS` / 测试共 6 处各写一遍，漏一处就是静默漂移。v1.0 把「一个能力是什么」收敛成模块级 `SPEC: Spec`
（名字/子命令/路由关键词/参数/示例/成本/安全标签/实现模块），toolgroup 侧改为 merge 派生视图：

| 派生视图 | 来源 | toolgroup 端 |
|---|---|---|
| action 列表 / schema enum | `REGISTRY.names()` | `ACTIONS = _LEGACY_ACTIONS + kit.ACTIONS_EXT` |
| help 文档 | `REGISTRY.docs()` | `ACTION_DOC.update(kit.DOC_EXT)` |
| 路由关键词 | `REGISTRY.keywords()` | `_KEYWORDS.update(kit.KEYWORDS_EXT)` |
| 分发 | `REGISTRY.handlers` | `HANDLERS.update(...)` |
| help 分组 | `REGISTRY.groups()` | 老布局 + `kit.GROUPS_EXT` |

**SPEC 生命周期**：`FAMILY_MODULES` 逐个 `import` → 取模块级 `SPEC` 与 `run` → `Registry.add()` →
`validate()`（名字/子命令重复/when·args 超长/example 非法 JSON/关键词权重/跨家族同权重撞车）→ 派生视图 →
`dispatch` 末端的实际分发。缺模块只进 `missing` 不阻断（支持分批落地）。

**分发路径**：`toolgroup.dispatch` →（老 20）直接调 handler /（家族）`kit.call` → `Registry.call` →
`sub` 归一化（空→默认、别名→canonical、未知→diff≈候选）→ `<family>.run(sub, task, params, budget)` →
`normalize_payload` 成标准 payload → 工具组统一裁剪与落盘。

**安全三件套**：`safety`（`roots()` = CWD + DATA_DIR、`resolve_read/write`、`trash` 回收站、`redact` 脱敏、
`check_url` + `METADATA_HOSTS` 防 SSRF、`MAX_*` 上限、`EXEC_ALLOW` 90 / `EXEC_DENY_EXES` 47 / `EXEC_DENY_PATTERNS`）、
`proc`（`shell=False`、`DEFAULT_TIMEOUT 30s`、`MAX_TIMEOUT 120s`、输出 ≤200KB、`ENV_ALLOW` 31 项）、
`optdep`（按**能力**判定而非 `import` 成功，缺依赖降级或诚实失败）。

**验收观**（新增一层）：

11. **能力翻倍而接口不变**——31 action / **101 子命令**仍是 **2 个工具**，schema `1,136 chars / 399 est_token`
    （预算 1,400/400 双项达标、enum 31/31 一致）；kit 基准 91 次调用 ok_rate **1.0000**、崩溃 **0**、
    tokens 中位 **79.0** / p95 **158.0**、延迟 p50 **4.09 ms** / p95 **40.82 ms**、超预算 **0**
    （`data/bench/kit.json`）。

边界：kits 家族各有独立红线（YAML 走内置子集、PDF 只提可解文本流/CID 与扫描件诚实报不可提取、
7z·RAR 只识别、剪贴板仅 Windows、`media` 的 JPEG 重编码在 PIL 残包时诚实报"需要 Pillow"、
`report` 只组装不编内容、`flow` ≤12 步），完整「声称/实际」对照见 [docs/TOOLBOX.md](docs/TOOLBOX.md) §7；
老 20 action 的规格与边界不变，见 [docs/TOOLGROUP.md](docs/TOOLGROUP.md)。

