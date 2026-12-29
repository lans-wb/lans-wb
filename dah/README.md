# DAH — 非 LLM 确定性 Agent 内核（v1.2.0）

> **公开核心版说明**：本仓库发布 DAH 的代码、文档与接入脚本，**不包含**作者的 `data/`（搜索/调用记录、上下文与经验库、缓存、记忆、项目产物）、本机 sidecar（SLM/guard/pc）、`skydive/`，以及 `tests/`（测试依赖本机 data 与真实样本）。外部 sidecar、DSH、本地模型/搜索服务均为可选集成，未配置时相关功能会降级或明确失败。`scripts/`、`bench/` 中的开发/基准脚本部分需要本机数据或可选依赖，不保证开箱即用。详见 [`NOTICE.md`](NOTICE.md)。

> 不依赖大语言模型与外部 API，完成「意图门控 → 澄清 → 规格确认 → 契约/计划 →
> 确定性执行 → 证据推理 → 门禁验收 → 反思学习」的闭环。
> 重点解决七件事：
> **① 大项目可交付（门禁定义完成 + 断点续传 + 影响面 + 规模压测）**
> **② 快（纯本地程序，核心阶段毫秒级）**
> **③ 上下文不丢（结构化账本 + FTS5 + 预算打包）**
> **④ 能力复用（MCP：接你的 RAG / 联网 / 计算机；也作为 MCP server 接 DSH）**
> **⑤ 思考可输出（think / thoughts.jsonl：真实决策步骤逐条展开，不是 LLM 生发）**
> **⑥ 会反思（失败→修复成功→结构化经验→下次项目的自动检查项）**
> **⑦ 会用设计系统 + 视觉理解（复用 DSH 离线设计库；本机多模态做截图评审）**
> **⑧ 可以直接当「模型」选进 DSH（OpenAI 兼容 gateway：思考流 + 确定性回答，不是 LLM）**

## 1. 它是什么 / 不是什么

**是**：

- 一个**确定性**的项目交付内核：需求先变成 `SPEC.md`，冻结成契约（文件/接口/CLI/依赖 + sha256），
  编译成任务 DAG，按里程碑生成与验收；完成 = guard 门禁通过（契约/编译/集成 import/pytest/入口/cleanroom）；
- 一个**可审计的推理器**：证据图 + 规则前向链 + 溯因排序 + 最小诊断集 + 探针 + 决策敏感度（`dah reason`）；
- 一个**会“出声思考”的系统**：`dah think` 把推理/决策步骤逐条展开，每步标注数值来源字段；
  `dah run` 把每个决策点写进 `.dah/thoughts.jsonl`，`dah trace` 可回放（不是模型自由发挥）；
- 一个**会反思的系统**：门禁失败→修复成功后沉淀结构化 Lesson（签名/根因/真实修复动作/适用角色），
  同类问题下次变成**确定性检查项**（`probe`），复用有命中计数（`dah lesson`）；
- 一个**大项目工具包**：状态机断点续传、AST 影响面、规模规划/里程碑切分、12 模块合成压测、确定性跨文件重构（`dah big`）；
- 一个**本地能力编排层**：MCP client 调你已有的 slm（RAG/联网）、pc（屏幕/窗口/键鼠/视觉）、guard（门禁）；
- 一个 **MCP server**：`mcp__dah__*` —— 默认**工具组 2 个工具 / 31 action**（`dah` / `dah_help`，schema 399 tokens，省 91.2%），
  `--mode full` 回滚为 **23 个工具**，DSH 直接调用（`docs/DSH.md`、`docs/TOOLGROUP.md`、`docs/TOOLBOX.md`）；
- 一个**通用工具箱**（v1.2.0，`dah/kit/`，11 家族 / 31 action / 101 子命令，全部走同一入口、可单独降级）：
  `file` 文件读写/列目录/搜索/打包 · `text` 正则/替换/统计/diff · `data` json/csv/yaml/sqlite 解析查询 ·
  `net` HTTP/网页正文/链接 · `sys` 系统信息/进程/端口/剪贴板（仅 Windows） · `time` 时区/日期计算/cron ·
  `media` 图片信息/EXIF/缩放/图表(SVG) · `doc` docx/xlsx/pptx/pdf 读取与最小写回 ·
  `store` 键值/队列/缓存（SQLite+WAL） · `report` 模板渲染/报告组装 · `flow` 多步编排（一次调用跑完流水线）；
  加上老 action 的新子命令：`decode` 的 APK（15）/ELF（6）、`code` 的 `apply`/`lint`、`context` 的 `round`
  ——合计 **101 个子命令**，常驻 schema 不变（新能力都挂在已有 action 下）。
- 一个**可被 DSH 当模型选中的端点**：本地 OpenAI 兼容 gateway（`dah/gateway`），
  在 DSH 模型选择器里注册为 `DAH Core（思考可见）` / `DAH Core Brief（只出结论）`；
  流式返回 `reasoning_content`（真实思考步骤）+ `content`（确定性结论），**不是 LLM**（`docs/MODEL.md`）；
- 一个**设计/视觉辅助层**：直读 DSH 插件 `dsh-ui-ux-pro-max` 的离线设计数据（88 风格/192 配色/74 字体对/
  119 UX 规则），生成项目自带美化 Web UI；`visual` 用本机多模态对截图做视觉评审；
- 一个**上下文保真**内存层与**经验复用**层（L0 轨迹 → L1 反思 → L2 规律 → 治理淘汰）；
- 一个**代码 / 计算 / 经验工具箱**（v0.6.0，走工具组）：`code` 在工作区内确定性读写改代码（`.dah_backups` 备份 +
  语法校验 + 失败回滚）、AST 结构解释、文本/正则检索、真跑 pytest 与脚本；`calc` 用 Decimal 做精确计算
  （`0.1+0.2=0.3`，支持百分号与 sqrt/round/min/max/sum/pi/e）；`learn` 把交付经验沉淀进自有 **FTS5 trigram 经验库**
  并检索/治理；`context build|resume|boost` 把任务/账本/经验/规格压成 ≤ 预算的上下文包（换会话接手、上下文将满时用）。
- 一个**解包 / 解码 / 取证工具箱**（v0.7.0，走工具组 `decode`）：文件类型识别（zip/gzip/bz2/xz/7z/rar/tar/
  PE/ELF/Mach-O/pyc/png/pdf/sqlite/文本…）、24 种编码解码与多层自动链（base64/base32/base85/hex/url/html/
  rot13/凯撒/摩斯/binary/进制/unicode 转义/quoted-printable/JWT/gzip/zlib/bz2/lzma…）、单字节 XOR 与凯撒爆破、
  strings 提取、熵分析、哈希识别/计算、压缩包列表与安全解压（拒绝路径穿越/符号链接/zip 炸弹；**加密包只识别不破解**）、
  PE/ELF 加壳启发式（UPX/ASPack/VMP… 节名+节熵+导入数+overlay）、PNG 尾随数据/文本块、PDF 静态特征、
  以及 40 条**技巧库**（可幂等写入自有经验库 `kind=technique`，之后可检索复用）。

**不是**：

- **不是 LLM 模型**：没有参数化知识、不做通用生成。它可以通过本地 gateway 以 OpenAI 协议
  注册进 DSH 模型选择器（`dah-core`），但被选中后只回答确定性内核能回答的问题
  （失败归因/规格/计划/设计/经验/能力边界，以及 v0.4.1 起的**知识检索**：本地 RAG 证据 +
  可选联网线索，均带出处），通用闲聊/任意代码生成会明确说明边界；
  它也不会自主调用 DSH 的工具（工具模式请用 MCP + LLM 模型）。
- 不是任意需求都能自动写出代码的魔法。确定性生成器只组合**已验证的模式**：
  当前可完整交付 `crud-cli`（json/csv 存储）、`data-report`（CSV 聚合）与
  `http-json-api`（标准库 HTTP JSON API + sqlite3 + 自动生成的 Web 管理页；
  `python main.py --selftest` 真实端口自检；pytest 覆盖真实 HTTP 集成）；其它项目走 scaffold
  （契约/计划/门禁/归因都给你，但不假装写完）。
- 不调用 LLM/云 API；联网只走本机 SearXNG（T3 线索），不做生成式总结。
- 视觉理解依赖**本机多模态端点**（llama.cpp 8082）与 pc sidecar；模型不可用时明确失败，不编造。
- DSH 插件里**没有暴露为 MCP server 的工具**，DAH 不能直接调用（只能由 DSH 模型编排，
  或 DAH 直读其离线数据，如 ui-ux-pro-max）。

## 2. 快速开始

需要 **Python ≥ 3.10**（核心仅使用标准库；可选依赖见 [NOTICE.md](NOTICE.md)）。Windows 下可直接用 `run.bat`（等价于 `python -m dah ...`），或直接执行 `python -m dah ...`。

```powershell
# 在克隆下来的仓库根目录执行
# 基本用法（无需外部 sidecar；核心推理/工具可直接运行）
python -m dah capability
python -m dah reason "Traceback (most recent call last): ModuleNotFoundError: No module named 'pandas'"
python -m dah think "Traceback (most recent call last): ModuleNotFoundError: No module named 'pandas'"

# 设计辅助（读取本机 DSH 设计插件的数据；未安装时会明确提示/降级）
python -m dah design "SaaS 数据看板 深色"

# MCP server / DSH 接入（可选；DSH 需自行安装）
python -m dah serve
python scripts\install_mcp.py --install
```

Python 解释器默认使用当前 `python`；可以用 `DAH_PYTHON` 指定其他解释器。运行时会自动创建本地 `data/`（可用 `DAH_DATA_DIR` 指定位置）。

> **完整交付 / cleanroom / RAG / 视觉** 等能力依赖可选的本机 sidecar（guard / SLM / pc）；公开版不附带这些 sidecar。未配置时这些流程可能降级或报错；核心推理、工具组、上下文与 MCP 服务仍可独立运行。`scripts/`、`bench/` 中的开发/基准脚本部分需要本机 `data/`、真实样本或额外依赖，不保证在无这些数据的克隆中直接可跑。

### DAH 工具组（省 token，v1.2.0 默认）

接口默认只注册 **2 个工具**：schema 1,136 chars ≈ **399 est tokens**（预算 1,400/400 双项达标；紧凑口径 1,052/375），
比完整模式（23 工具 / 12,590 chars ≈ 4,510 tokens）省 **91.2%**；每次调用只回**一块**文本，
受 `budget_tokens`（默认 600，范围 120~4000）硬约束。

- **31 个 action** = 20 个老 action（交付/排障/规格/推理/设计/代码/计算/解码/经验/上下文…）+ **11 个 kit 家族**
  （`file` `text` `data` `net` `sys` `time` `media` `doc` `store` `report` `flow`，92 个家族子命令；
  连同 `decode`/`code`/`context` 的新增子命令，全库 **101 个子命令**）。
- 主入口 `dah`：`{"action": "<31 个之一>", "task": "自然语言", "params": {...}}`；省略 `action` 按 `task` 自动路由
  （路由歧义/失败会**自动补 3 条相关上下文**）；家族类 `action` 用 `params.sub` 选子命令；不确定就调 `dah_help`。
- 安装/回滚：`run.bat install-mcp`（默认 group）；`python scripts\install_mcp.py --install --mode full` 回滚 23 工具；
  `--check` 查状态、`--remove` 卸载；**重启 DSH 生效**。
- **常驻开关**：`run.bat dah off` / `on` / `status` —— 关掉即省 **399 tokens/请求**（工具回懒加载，模型需先激活），
  **下一次请求生效、不用重启**；`description`/`keywords` 保留，路由器索引仍能匹配到它。
- **DSH 调用率（v1.0 适配层）**：工具被 MCP 懒加载隐藏过，实测 **48 个主会话 / 17,390 次调用里工具表可见 0 次、
  DAH 被调用 4 次（0.02%）**。现已 `pinned: true` 常驻（+399 tokens = 工具表 2.7%），描述改为
  **「需要工具优先调它……做不了再自己造工具」**。度量与复验：`scripts/bench_dsh_usage.py`（`--split/--gate`）、
  [docs/DSH_ADOPTION.md](docs/DSH_ADOPTION.md)、[docs/BENCH.md](docs/BENCH.md) §11.6。
- 手册：[docs/TOOLGROUP.md](docs/TOOLGROUP.md)（老 20 action 规格）· [docs/TOOLBOX.md](docs/TOOLBOX.md)
  （家族层架构/安全/扩展/边界）· 实测数字 [docs/BENCH.md](docs/BENCH.md) §11.5。

## 3. 实测结果（2026-11-18，本机全本地、零 API）

> 以下数据来自作者本机环境（包含 `data/` 与外部 sidecar）；公开版不包含这些本地数据/副项目，因此不能直接复现全部数字。核心推理/工具能力可在公开版中独立运行。

| 维度 | 结果 |
|---|---|
| 全量测试 | **1,766 passed + 1 xpassed / 509.47s**（v1.2.0；1,767 条 collected，failures 0；其中 kit 套件 **263 条**、DSH 适配 **11 条**：描述决策优先/配置常驻/度量口径；junit `data/bench/junit_v11.xml`） |
| 一条命令验收 | `accept --full` → **hard_ok=True，9/9 PASS**（`data/bench/acceptance_v02.json`） |
| 交付能力 | expense-cli / task-cli / sales-report：4 层里程碑 + cleanroom 全通过（11.9~13.4s）；http-json-api 14 文件（含 Web UI）16.4s |
| 大项目规模 | 12 模块合成项目：**77 文件 / 77 任务 / 4 层 / 并行宽度 27**；规划+校验+生成 6.9ms；`synth12v2` 4 门禁全过 17.7s |
| 断点续传 | 全量 10.4s → 失败续传 3.8s（只重做受影响层）；已交付项目 `--resume` 0.009s 返回 |
| 影响面 | 120 文件项目 **127ms**（受影响文件/符号/测试/循环依赖） |
| 确定性推理 | 18/18 top-1 归因；P95 **2.79ms**（含真实门禁归因用例）；门禁失败自动落盘 `.dah/reason_L*.json` |
| 大声思考 | 失败归因 **8 步**思考流（证据→规则→假设后验→最小诊断集→探针→结论），<5ms；数字均标注来源字段 |
| 反思经验 | 真实历史故障回放：旧工程 **24 处命中**、修复后新工程 **0 命中**；probe 防误报（自身包/精确模式） |
| 设计系统 | 直读 ui-ux-pro-max：88 风格 / 192 配色 / 74 字体对 / 119 UX 规则；查询→9 个 palette token + CSS 变量 |
| 视觉理解 | 本机多模态对 1440×1100 截图给出布局/对比度/组件级中文评审；视觉评审→模板修复→复审闭环 |
| 上下文保真 | 12.1k 字符 → 1.9k 字符（6x）：关键事实召回 **100%**；同预算头/尾截断仅 15~17% |
| 桥接性能 | 热调用 P50 **0.18ms**（fake echo）/ **0.46ms**（真实 slm ping）；startup 0.6s/进程 |
| MCP | 官方 SDK 2.3.0 真跑通；默认工具组 **2 个** `mcp__dah__*`（**20 action**；`--mode full` 为 23 工具）；DSH 已挂载并真实调用 |
| 工具组（v0.7） | 20 action / schema **1,057 chars ≈ 387 tok**（比 23 工具省 **91.4%**）；**20/20** 调用成功、单次中位 **116.5 tok** / max 259 / 超预算 **0**；路由 **31/31 = 100%**；热态 p50 **3.2ms**、p95 6.4ms |
| 解包解码（v0.7） | `decode` 14 子命令 / 24 codec / 40 条技巧库；解码基准 **63/63 = 1.0000**（合成样本、0 崩溃）；触发基准 **46/46 = 100%**；真实文件冒烟：PE/ELF 头、pyc 版本、zip 列表+安全解压、SQLite/文本识别、base64→gzip 链、XOR 命中 0x37、JWT 解析，全部 ok |
| 模型模式（v0.4） | DSH 官方 headless CLI 选中 `dah-core` 真跑：**exit 0 / 1.14s**，gateway 请求 0→2，返回 **7 步思考 + 失败归因（import_error / 0.846）** |
| 模型模式性能 | `/v1/models` P50 **0.70ms**；失败归因 P50 **≈1.3ms**；规格/设计 12~15ms；首字 P50 **≈1.2ms**；并发 **≈1340 req/s**（4 workers） |
| 模型模式修复（v0.4.1） | DSH 真实会话「只重复我说的话」根因=title 路由误命中（system 里 MCP 工具说明含 `title`）；修复后真实回放：普通提问→能力边界、标题请求→`你能干什么`、模型切换通知被跳过；44 个 gateway 测试全过 |
| 知识路由（v0.4.1，接 SLM RAG） | 本地 RAG 命中 → **证据+出处**（0.36s，T0 文档带 citation）；本地无相关证据 → 本地 SearXNG 线索（0.4~2.8s，标 T3 未验证）；相关性过滤挡住「问 DFA 却命中审计报告」等误召回 |
| 诚实失败 | 不支持的 Node.js SPEC：1.7s 内 `failed` + 原因 + 下一步，不伪造完成；无 VLM 时视觉明确失败 |

完整数据与复现命令见 [docs/BENCH.md](docs/BENCH.md)；交付证据在 `data/demo/<project>/.dah/`。

## 4. 架构

```
用户输入
  → ① intent.py          意图门控（确定性规则 + 六维缺失检测）
  → ② clarify.py/spec.py 澄清问题（VoI）+ 规格确认书 SPEC.md
  → ③ planner.py         契约 → TaskCard DAG（4 层里程碑）
  → ④ tools.py/runner.py/patterns/  工具注册表 + 确定性执行 + 模式化生成
  → ⑤ guard_bridge.py    guard 门禁（契约/编译/import/pytest/入口/cleanroom）
  → ⑥ diagnose.py + reason/  失败归因快路径 + 深度推理（证据图/溯因/最小诊断集/探针）
  → ⑦ context/           事实账本 + FTS5 + 预算打包（上下文保真）
  → ⑧ experience.py      L0 轨迹 → L1/L2 经验 → 治理 + 检索
  → ⑨ assemble.py        模板+槽位组装（只引用证据，不生成新事实）

v0.2 扩展：
  bigproject/   断点续传状态机 · AST 影响面 · 规模规划 · 合成压测 · 确定性重构
  bridge/       MCP client：slm(RAG/联网) · pc(屏幕/键鼠/视觉) · guard(门禁)
  mcp/ + mcp_server.py  MCP server：把 23 个能力暴露给 DSH（mcp__dah__*）

v0.3 扩展：
  think.py + reason/thoughts.py   思考流：step/JSONL/render/from_file（真实字段，不编造）
  reflection.py                    反思：LessonStore(signature/hits/治理) + probe 确定性检查项
  bridge/design.py                 设计系统：直读 DSH ui-ux-pro-max 离线 JSON（无 LLM）
  bridge/visual.py                 视觉 QA：截图 → 本地多模态 → 结构化 findings（无模型则失败）

v0.4 扩展（模型模式）：
  gateway/protocol.py · server.py  OpenAI 兼容端点（/v1/models、/v1/chat/completions、SSE 思考流）
  gateway/router.py                确定性路由：title/compact/failure/spec/plan/design/lesson/capability/default
  gateway/knowledge.py             v0.4.1 知识路由：本地 RAG（slm）+ 相关性过滤 + 可选联网线索（--no-web 关闭）
  外部：llm-pi-ai provider（dah-core/dah-core-brief）→ DSH 模型选择器；MCP 默认工具组（2 工具，--mode full 回滚 23 工具）
```

可选外部集成（均不随本仓库分发）：

- **guard sidecar**：确定性门禁（契约/门禁/cleanroom/归因/影响面）；通过 `DAH_GUARD_SIDECAR` 指定，不存在时使用内置降级门禁。
- **SLM sidecar**：本地 RAG / SearXNG 联网 / codebank / code graph；通过 `DAH_SIDECAR_ROOT`、`DAH_CODEBANK_DIR` 配置。
- **pc sidecar**：屏幕/窗口/键鼠/视觉（带安全审计）；通过 `DAH_SIDECAR_ROOT` 配置；视觉还需本地多模态端点。
- **DSH（DeepSeek Harness）**：可把 DAH 作为 MCP 工具或 OpenAI 兼容端点接入；DSH 本身不随仓库分发。
- **设计数据**：可读取 DSH 插件 `dsh-ui-ux-pro-max` 的离线数据（MIT；运行时读取，不随库分发）。
- **旧 SLM Workstation**：仅作工程经验参考，本仓库不包含其代码。

## 5. 关键设计决策

| 问题 | 决策 | 原因 |
|---|---|---|
| 没有 LLM 怎么"理解"需求？ | 规则 + 结构化 SPEC + 澄清循环；明确性与缺失维度可量化 | 不猜；把模糊性推回澄清，把可选性固化进契约 |
| 没有 LLM 怎么"写代码"？ | 已验证模式库 + 蓝图参数化组合 | 输出可预测、可测试、可重复；能力边界由模式目录定义 |
| 怎么保证"真的完成"？ | guard 门禁 + cleanroom；终态只有 success/failed | 完成 = 门禁通过，不是模型自述 |
| 没有 LLM 怎么"有思考深度"？ | 证据图 + 规则前向链 + 溯因 log-odds + 最小诊断集 + EIG 探针 + 决策敏感度 | 每步可审计可复现；证据不足就低置信度/待验证，不硬猜 |
| 思考过程怎么输出？ | `think` 把结果字段逐条转写为步骤（title/detail/evidence/decision/confidence），不生成新文本 | “大声思考”= 真实决策链回放，而不是编一段像思考的话 |
| 大项目怎么不从头再来？ | `.dah/state.json` 状态机 + 漂移检测 + `run --resume` | 失败是常态；续传必须便宜且安全 |
| 改代码怎么不炸？ | AST 影响面 + 确定性重构（dry-run/歧义拒做/journal） | 大项目的风险在改动传播，不在生成 |
| 经验怎么不越用越差？ | Lesson 只来自真实证据+真实修复动作；签名归一化去重；probe 防误报；生命周期治理 | 防止“加记忆反而变差”；宁可没有检查项，也不产生假检查 |
| 界面怎么美化？ | 复用 DSH 设计库的数据 → CSS 变量/字体/版式/UX 规则 → 生成器产出 Web UI；`visual` 复审 | 不靠模型审美；设计约束可复现，视觉问题能被截图评审发现 |
| 视觉理解怎么做？ | pc sidecar 截图 → 本机 llama.cpp 多模态 → 结构化 findings | 全本地、不调云端；模型不可用就明确失败 |
| 怎么“直接当模型”用？ | OpenAI 兼容 gateway + DSH `llm-pi-ai` provider 注册；SSE 流式 `reasoning_content` + `content` | 模型选择器只认协议，不认参数；确定性内核也能按该协议回答它的能力范围 |
| 能力怎么复用你的 RAG/联网/计算机？ | MCP 协议：DAH 作 client 调 sidecar；作 server 暴露给 DSH | 不重写你的资产；协议化后工具可替换、可审计 |
| 上下文怎么不丢？ | 事实抽取 → FTS5 → 分层预算打包 + citation | 压缩的是组织方式，不是信息；关键事实优先级 0 永不丢 |

## 6. 数据与目录

> 以下 `data/` 是运行时目录，**不随公开仓库发布**；首次运行时自动创建。搜索/调用记录、上下文/经验库、缓存等本地数据都在这里，已由 `.gitignore` 排除。

```
data/
  projects/<name>/            项目工作区（SPEC.md、代码、.dah/ 状态/门禁/推理/影响面/思考流/报告）
  demo/                       demo SPEC、结果、视觉截图（ui_demo.png / ui_demo_fixed.png）
  trajectories/               L0 轨迹
  experience.db               经验库（L1/L2）
  lessons.db                  反思经验库（失败→修复→检查项；driver 修复成功后写入）
  context.db                  全局上下文账本（CLI context 用）
  bridge/                     桥接：web 缓存 / 截图 / pc 审计日志
  guard/projects.db           guard 项目数据库（复用用户 sidecar）
  bench/latest.json           最近基准结果
  bench/acceptance_v02.json   最近一次真实验收报告
  bench/model_e2e.json        模型模式端到端报告（DSH headless → gateway → DAH）
  gateway_requests.jsonl      gateway 请求日志（截断文本，不含完整 prompt）
```

## 7. 验证方式

公开版不包含 `tests/` 及作者的 `data/`、真实样本与本机 sidecar；完整测试套件依赖这些本机数据。在无 `data/` 的开发机副本中，代表性的 144 个单元测试（calc / kit_text / gateway / spec）通过；完整套件在作者环境的记录为 1766 passed + 1 xpassed（见基准文档），但未随公开版发布。公开仓库只保留核心与可独立运行的入口。

可这样冒烟（会生成本地 `data/`）：

```powershell
python -m dah capability
python -m dah reason "Traceback (most recent call last): ModuleNotFoundError: No module named 'pandas'"
python -m dah think "Traceback (most recent call last): ModuleNotFoundError: No module named 'pandas'"
```

> `demo` / `run` 的 cleanroom 交付需要 guard sidecar；公开版未附带该 sidecar，未配置时这些流程可能报错或降级。

架构与边界：[ARCHITECTURE.md](ARCHITECTURE.md)、[docs/REASONING.md](docs/REASONING.md)、
[docs/THINKING.md](docs/THINKING.md)、[docs/REFLECTION.md](docs/REFLECTION.md)、
[docs/BIGPROJECT.md](docs/BIGPROJECT.md)、[docs/BRIDGE.md](docs/BRIDGE.md)、
[docs/VISION.md](docs/VISION.md)、[docs/DSH.md](docs/DSH.md)、[docs/TOOLGROUP.md](docs/TOOLGROUP.md)、
[docs/MODEL.md](docs/MODEL.md)；
基准结果：[docs/BENCH.md](docs/BENCH.md)；验收证据与已知边界：[docs/DELIVERY.md](docs/DELIVERY.md)。

---

## 8. 许可

本仓库代码与文档以 **MIT** 许可发布，见 [`LICENSE`](LICENSE)。可选第三方依赖与外部集成不随仓库分发，详见 [`NOTICE.md`](NOTICE.md)。
