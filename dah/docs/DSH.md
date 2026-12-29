# 接 DSH：DAH 作为 MCP server（`mcp__dah__*`）

> 目标：让 DSH（或任意 MCP 客户端）直接调用 DAH 的确定性能力——意图门控、澄清、SPEC、
> 任务规划、真实交付、门禁、推理、上下文账本、联网研究、计算机操作。
> 全程本地、无 LLM、无外部 API；协议是标准 MCP stdio（JSON-RPC 2.0，换行分隔）。

## 1. 工作原理

```
DSH ── @deepseek-ai/dsh-mcp-client ──stdio──> python -m dah.toolgroup   （默认：工具组 2 工具 / 单块结果）
                                              或 python -m dah.mcp_server（--mode full：完整 23 工具）
                                               │
                                               ├─ 本地纯 Python 子系统（intent/spec/plan/run/gate/reason/context/…）
                                               └─ 作为 MCP client 再拉起 slm/guard/pc 三个 sidecar（RAG/联网/计算机）
```

- DAH 自己实现了一个**零依赖 MCP 协议层**（`dah/mcp/protocol.py`）：initialize / notifications/initialized /
  ping / tools/list / tools/call / resources/list / prompts/list，错误码 -32700/-32601/-32602/-32603。
- 服务端 `dah/mcp/server_core.py`：顺序执行保证确定性；工具异常转 `isError` 不中断会话；
  stdout 只写协议帧（任何误 print 会被重定向到 stderr）。
- 客户端兼容性：官方 Python `mcp` SDK 2.3.0（modern `server/discover` 探测 + legacy initialize 回退）
  实测通过；本机 DSH 桌面版已成功挂载（见 §5）。

## 2. 安装（一条命令）

```powershell
cd <repo-root>
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --check     # 查看状态
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --install   # 幂等安装（自动备份）
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --remove    # 回滚（字节级还原）
```

默认写入 `--mode group`（`args: [-m, dah.toolgroup]`，2 个工具 / 单块结果，详见 §3）；
`--mode full` 写入 `args: [-m, dah.mcp_server]`（完整 23 工具，§4）。两种模式只差这一个模块行，
其余 entry 结构与标记段不变，可反复幂等切换。

安装动作等价于在 `~/.dsh/profiles/<profile>/cordis.patch.yml` 的 `- insert:` 块里、
`mcp-slm-tools` 之前插入：

```yaml
# >>> dah-mcp（由 scripts/install_mcp.py 管理；删除本标记段即可回滚）
- id: mcp-dah
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: dah
    transport: stdio
    command: <slm2-root>\.venv\Scripts\python.exe
    args: [-m, dah.toolgroup]
    cwd: <repo-root>
    toolCallTimeoutMs: 600000
# <<< dah-mcp
```

安装脚本特性：幂等（装两次不重复）、改前备份 `cordis.patch.yml.bak-dah-<ts>`、
`install → remove` 与原文**字节级一致**、保留 UTF-8 无 BOM/CRLF、`--home/--profile` 可指向任意 DSH 目录（测试用）。
真实配置校验：`--check` 会真跑子进程验证 `import dah, dah.mcp_server` + cwd。

**重启 DSH 后生效**（关闭再打开桌面应用，或重启 dsh web 进程）。本机实测：安装后无需手动重启，
桌面应用在下一轮已自动挂载 `dah`。**注意**：DAH 不是 LLM，MCP 模式下它是工具服务器，
在 DSH 会话里以 `mcp__dah__*` 工具的形式出现（也可被 MCP 路由懒加载披露）。
**v0.4 起还有第二种接入**：通过本地 OpenAI 兼容 gateway 把它注册成 DSH 的 provider，
模型选择器里出现 `DAH Core（思考可见）` / `DAH Core Brief（只出结论）`，见 [docs/MODEL.md](MODEL.md)；
两种模式可共存（工具模式给 LLM 调，模型模式直接回答确定性能力范围内的问题）。
v0.4.1 起模型模式新增 `knowledge` 路由：知识型问题走本地 RAG（slm sidecar）给证据+出处，
本地无相关证据时可用本机 SearXNG 给线索（`--no-web` 可关）；并修复了
「在 DSH 里问它只重复用户的话」的 title 路由误命中问题（详见 MODEL.md §5.1）。
server 升级新增工具后，需要重启 DSH（或重新拉起 MCP server）才能看到最新工具表。

## 3. 工具组模式（v0.7.0 默认）：2 个工具、20 action、单块结果

安装脚本默认 `--mode group`，DSH 侧只看到两个工具：

| 工具 | 作用 | 参数 |
|---|---|---|
| `mcp__dah__dah` | 主入口：**20 个** canonical action；`action` 省略时按 `task` 自动路由 | `action`, `task`, `params`, `budget_tokens=600` |
| `mcp__dah__dah_help` | action 目录（等价 `action=help`），`query` 可过滤 | `query=""` |

- **为什么**：23 工具形态的 schema 是 12,590 chars ≈ 4,510 est tokens 常驻开销，且每次调用返回**两块**文本
  （`summary` + 完整 `data` JSON）；工具组是 **1,057 chars / 387 est tokens（-91.4%）**、**单块**文本、
  受 `budget_tokens` 裁剪，完整结构落盘 `data/toolgroup_logs/` 并在结果 `log：` 给出绝对路径。
- **20 个 action**：`help` `deliver` `verify` `diagnose` `reason` `think` `research` `spec` `design` `vision`
  `computer` `recall` `context` `bigproject` `code` `calc` `decode` `learn` `capability` `bridge`——能力上覆盖 §4 列出的
  23 个工具；v0.6 新增 **`code`**（代码读写/解释/检索/跑测试）、**`calc`**（Decimal 精确计算）、
  **`learn`**（经验沉淀 + 自有 FTS5 经验 RAG）、**`context build|resume|boost`**（上下文重建）；
  v0.7 新增 **`decode`**（解包/解码/编码识别/二进制与加壳取证，`dah/forensic.py`，24 codec + 14 子命令 + 40 条技巧库）。
  参数表、别名、自动路由规则与示例见 [TOOLGROUP.md](TOOLGROUP.md)。
- **自动机制**：只传 `task` 且**路由失败/歧义**时自动补 3 条相关上下文（`_boost_lines`，不扫盘）；
  `deliver`/`verify`/`decode` **每次跑完**自动沉淀一条经验（`_attach_capture`/`_decode_capture`，
  成功记 `ok`、失败记 `failed`；测试临时目录与 `DAH_AUTOCAPTURE=0` 会跳过）；
  v0.7 新增 **`_cross_hint`**——你显式传了别的 action、但文本强信号指向 `decode`/`calc`/`code`/`diagnose` 时，
  结果最前面会多一行「提示：…」（**只提示、不偷换**）；技巧库用 `{"action":"decode","params":{"sub":"technique","seed":true}}` 幂等写入经验库。
- **返回长这样**（单块，`isError` 恒 `false`）：

  ```
  DAH[capability] ok 0.3s budget=600
  结论：…
  关键：
  · …
  证据：…
  下一步：…
  log：<repo-root>\data\toolgroup_logs\20261121-103039-315-capability.json
  ```

- **看模式对不对**：`install_mcp.py --check` 打印 `模式: group（模块 dah.toolgroup；期望 group）` 与
  `模式一致: 是`（JSON 字段 `mode` / `module` / `expected_mode` / `mode_ok`）；退出码 0 = 已安装且模式一致、
  结构完整、python 与 cwd 有效、dah 包可导入。
- 不经 DSH 也能自检：`python -m dah.toolgroup --version` / `--list-tools` / `--selftest`。
- 回滚 23 工具：`--install --mode full` 后重启 DSH。

## 4. 工具清单（23 个，完整模式 `--mode full`，前缀 `mcp__dah__`）

| 工具 | 作用 | 典型参数 |
|---|---|---|
| `intent` | 意图门控：需求是否明确 + 缺失维度 | `text`, `context` |
| `clarify` | 澄清问题（VoI 排序）+ 规格草稿 | `text`, `limit`, `answers` |
| `spec` | 生成/冻结 SPEC.md | `text`, `answers`, `out` |
| `plan` | SPEC → 任务 DAG（只规划） | `spec_path`, `workspace` |
| `run` | 真实交付（生成→门禁→修复→报告，长任务） | `spec_path`, `workspace`, `cleanroom`, `max_repairs` |
| `gate` | 对已有工作区重跑门禁 | `workspace`, `milestone`, `cleanroom` |
| `status` | 项目状态 / 下一步（读 `.dah/`） | `workspace` |
| `capability` | 能力边界目录 | — |
| `reason` | 确定性推理：failure / spec / risk / decision | `text`, `mode`, `options`, `criteria`, `weights` |
| `context` | 上下文事实账本 add/search/pack/stats | `action`, `text`, `query`, `workspace` |
| `experience` | L0/L1/L2 经验检索与治理 | `action`, `query` |
| `research` | 多查询研究：本地 RAG + Web → 去重 → 抓正文 → 跨源一致 | `queries`, `use_rag`, `fetch_top` |
| `bridge_status` | slm/guard/pc 桥接状态（可真实探测） | `probe`, `timeout_s` |
| `computer` | 本机屏幕/窗口/键鼠/视觉（带安全门与审计） | `action`, `params` |
| `bigproject_state` | 大项目阶段/里程碑/漂移 | `workspace` |
| `bigproject_resume` | 断点续跑计划 | `workspace` |
| `bigproject_impact` | AST 改动影响面 + 建议任务 | `workspace`, `changed` |
| `bigproject_scale` | SPEC/合成项目规模规划 | `spec_path`, `modules`, `kind` |
| `bigproject_rename` | 确定性符号重命名（默认 dry-run） | `workspace`, `old`, `new`, `apply` |
| `think` | 大声思考：推理/决策步骤逐条输出（非 LLM 生发） | `text`, `mode`, `workspace` |
| `design` | 设计系统建议（复用 DSH ui-ux-pro-max 离线数据） | `query`, `platform` |
| `visual` | 视觉 QA：截图 + 本地多模态评审 | `action`, `image`, `url`, `question` |
| `lesson` | 反思经验：list/search/stats/govern/probe | `action`, `query`, `workspace` |

推荐顺序：`intent → clarify → spec → plan → run`；失败用 `reason(mode="failure")` 归因、`think` 展开
思考步骤，再 `gate` 复验；修复成功后用 `lesson` 查经验 / `probe` 做预防检查；做界面先用 `design`
拿设计系统，再用 `visual` 做视觉验收；跨轮细节用 `context` 保存/检索；外部资料用 `research`；
本机操作先 `computer(window_list)` 再动作。

## 5. 实测证据（本机，2026-11-18）

| 项 | 结果 |
|---|---|
| 官方 SDK 兼容 | `mcp` 2.3.0 真子进程：initialize（回显 2025-11-25）/ tools/list(23) / tools/call（intent、context、spec、plan、capability、reason、think、design、lesson、research、computer、bridge_status 等）全部成功 |
| DSH 桌面挂载 | 已安装 `mcp-dah`；DSH 会话通过 MCP 路由披露 `dah` 后真实调用 `mcp__dah__capability` / `mcp__dah__reason` 成功（19 工具快照；重启后为 23） |
| `reason` 延迟 | 失败归因 20ms（含规则链+溯因+探针），后验 0.846，EIG=0.298 |
| `think` 延迟 | 8 步思考流 <5ms（含证据图+规则+溯因+最小诊断集+探针） |
| `design` | 直读 ui-ux-pro-max 离线库：88 风格 / 192 配色 / 74 字体对 / 119 UX 规则；查询「SaaS 数据看板 深色」→ Data-Dense Dashboard + 9 个 palette token |
| `visual` | 本机 8082 本地多模态：对 1440×1100 截图给出布局/对比度/组件级中文评审（真实结果见 docs/VISION.md） |
| `bridge_status(probe)` | 2.1s（真实拉起 3 个 sidecar：slm 35 / guard 7 / pc 12 个工具） |
| `research` | Web+RAG：18 来源 / 4 事实 / 3 缺口，约 4.7s |
| `computer(screen_info)` | 0.62s（1920×1080 / DPI 96） |
| 协议层 | `dah serve` 与 `python -m dah.mcp_server` 等价可用；`--list-tools` / `--version` 诊断 |

## 6. 排障

- **看不到 mcp__dah__***：先 `--check`；确认 `cwd` 是 `<repo-root>`、python 是 `<slm2-root>\.venv\Scripts\python.exe`；
  DSH 需要重启（或用 MCP 路由的 `search_and_activate(serverName="dah")` 懒加载披露）。
- **工具超时**：`run`/`gate`/`research` 是长任务；安装条目已设 `toolCallTimeoutMs: 600000`（10 分钟）。
- **sidecar 不可用**：`bridge_status` 会返回 available=false；相关桥接工具返回 `ok=False + hint`，不伪造结果。
- **协议不兼容**：服务端对未知方法返回 -32601 触发标准回退；若客户端强制 modern
  `server/discover`，需在 `server_core.py` 补该方法（当前故意不实现，依赖 SDK 回退）。
- **回滚**：`scripts/install_mcp.py --remove`；备份文件 `cordis.patch.yml.bak-dah-<ts>` 可直接覆盖还原。
