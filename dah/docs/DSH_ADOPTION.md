# DSH × DAH 适配层：调用率实测与「教会模型调用」的修复

> 一句话结论：**工具组做得好 ≠ DSH 会调用**。改动前实测 48 个主会话 / 17,390 次工具调用里，
> 分组模式工具（`mcp__dah__dah`）出现在工具表里的会话 = **0**，DAH 被调用 **4 次（0.02%）**，
> 且那 4 次全是 **23 工具老模式**的 `capability/reason/experience`。
> 本轮把「结构上不可调用」修成「常驻可调用」，并把口径定成
> **「需要工具时优先调它；它做不了，再自己造工具」**，同时给出可复算的度量脚本。

---

## 1. 怎么量的（不靠模型自述，只读会话日志）

数据源：`$DSH_HOME/sessions/<project>/<session>/session.v4.jsonl.zstd`（DSH 事件流，zstd 压缩 JSONL），只读。

| 概念 | 判定规则（写死在脚本里，改口径必须改版本号） |
|---|---|
| 真人提问 | `user/message` 且 `source.kind == "user"`。AGENTS.md、MCP 目录、runtime context、技能目录、team message、审批通知全部按 `source.kind` 排除 |
| 工具调用 | `tool/call` 事件的 `data.name` |
| DAH 可见 | 某次 `request/header` 的 `tools[]` 里出现 `mcp__dah__dah`（**不可见 = 结构上不可调用**） |
| 会话形态 | `group`（2 工具）/ `legacy`（23 工具）/ `hidden`（不在工具表） |
| 机会窗口 | 真人提问命中能力家族信号。**严格口径**只算内建工具做不到的家族（decode/data/office/time/media/report/text）；`error/calc/net` 在闲聊里会误命中，只进宽口径 |
| 命中 | 该机会所在的 segment（或紧邻下一个 segment）里出现 `dah` 调用 |

复算：

```powershell
# 全量
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py
# 只看明细 / 前 12 条未覆盖样本
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py --detail
# 前后对照（重启 DSH 后用这条复验）
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py --split 2026-11-22
# 门禁：严格口径覆盖低于 60% 时退出码 1
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py --gate 0.60
```

产物：`data/bench/dsh_usage.json`；**基线快照**：`data/bench/dsh_usage_baseline.json`。

---

## 2. 基线（改动前，2026-11-21 20:5x）

| 指标 | 实测 |
|---|---|
| 主会话 / 子代理会话 | 48 / 82 |
| 真人提问 | 230 |
| 工具调用 | 17,390 |
| 会话形态 group / legacy / hidden | **0 / 1 / 47** |
| 分组模式工具可见会话 | **0 / 48（0.0%）** |
| DAH 总调用 | **4 次 = 工具调用的 0.02%**（全部 legacy 模式，全部发生在开发会话里） |
| 路由器激活调用 | 25 次，**其中参数提到 dah 的只有 2 次** |
| 严格口径机会 / 命中 | 23 / 1 → **4.35%** |
| 宽口径（T1）机会 / 命中 | 51 / 1 → **1.96%** |
| 不可见会话里的 T1 命中 | **0 / 49 = 0%** |

按家族（机会/命中）：`calc 0/18`、`net 0/17`、`error 0/16`、`decode 0/11`、`data 1/7`、
`flow 0/6`、`text 0/6`、`sys 1/4`、`office 0/1`、`media 0/1`、`file 0/1`、`time 0/1`、`report 1/1`。

未命中时模型改用了什么：`pwsh×1432`、`edit×821`、`read×452`、`write×140`、`grep×84`、
`send_message×65`、`wait_agent×64`、`memory×45`…… 也就是说这些机会全被**内建工具+多步命令**顶掉了。

Token 对照：工具表均值 ≈ **14,752 tokens/请求**；DAH 两个工具 schema = **1,136 字符 ≈ 399 tokens = 2.7%**。

---

## 3. 为什么是「0」（三个独立原因，各有数据支撑）

1. **结构上不可见（主因）**
   `@sutong12/dsh-mcp-lazy` 默认把兼容 MCP 的工具从工具表隐藏，只注入一段目录索引，
   模型必须先调 `mcp__router__search_and_activate` 才能看见。48 个会话里 DAH 可见 = **0**，
   而全量历史只有 **2 次**激活参数提到 dah —— 说明模型既不知道它存在，也不会为它花一次往返。
2. **目录广告是过期的**
   `profiles.json` 里 dah 的描述/关键词只覆盖旧的 20 个 action（交付/验收/门禁/排障/检索/设计/经验/大项目/截图），
   v1.0 的 11 个家族（文件/文本/数据/网络/系统/时间/媒体/文档/存储/报告/多步）**一个字都没提**——
   于是「读个 Excel」「解析 JSON」「算时区」这类高频活根本匹配不到。
3. **长指令不改变工具选择**
   全局 `AGENTS.md` §10 早就有完整的「信号→action」表，但实测 0 次自然调用。
   **写在指令里的规则，敌不过「工具表里没有这个工具」+「内建工具已经够用」这两件事。**

结论：把工具做全、把文档写细，都不解决调用率；**先解决可见性，再解决「和谁比更省/什么时候用它」的表述**。

---

## 4. 修了什么（五层，按杠杆从大到小）

### 第 1 层：常驻（结构）—— 让工具真的在工具表里

`~/.dsh/profiles/desktop/cordis.patch.yml` 增加 `mcp-lazy-manager` 覆盖段：

```yaml
- id: mcp-lazy-manager
  config:
    mode: manager
    serverProfiles:
      dah:
        pinned: true            # 常驻：工具常显、免激活
        description: '…'        # 面板/索引展示用
        keywords: [报错, 乱码, 解压, base64, 文件, 正则, json, csv, sqlite, 接口, 下载,
                   系统, 时间, 时区, cron, 图片, exif, word, excel, pdf, 报告, 流水线, 算数, 交付]
```

- `pinned` 的语义（读源码确认）：**工具常显、不进提示词索引**；配置优先于面板写入。
- 代价：**+399 tokens/请求**（工具表 14.7k 的 2.7%），前缀缓存后边际趋近 0。
- 收益：从「必须多一次往返才能看见」变成「和 `read`/`pwsh` 并列在同一张表里」。
- 同步写了 `<profile>/.dsh-mcp-lazy/profiles.json`（面板显示一致），配置是权威来源。

**开关（v1.1）**：`run.bat dah off` / `on` / `status` —— 只改 `pinned` 这一个布尔值，**下一次请求生效、无需重启**；
`off` 后工具回懒加载（模型需先 `mcp__router__search_and_activate(serverName="dah")`），
`description`/`keywords` 保留（路由器索引仍能匹配）。`off` = 省 399 tokens/请求。

**调用成本实测**（2026-11-21 22:5x，读最近 10 个会话的 `tool/result` 事件，按 `est_tokens` 口径）：

| 工具 | 调用数 | 结果中位 tokens | p90 | max |
|---|---|---|---|---|
| `read` | 803 | **1,136** | 3,121 | 16,960 |
| `pwsh` | 1,901 | **238** | 985 | 9,768 |
| `grep` | 188 | 257 | 1,124 | 2,906 |
| `edit` / `write` | 1,417 / 366 | 29 / 37 | 31 / 40 | 48 / 43 |
| `mcp__dah__dah` | 5 | **517** | — | 581 |

诚实结论：**DAH 单次结果不是最便宜**（比 `pwsh`/`edit` 贵，比 `read` 便宜），但它**有硬上界**
（`budget_tokens`，默认 600、范围 120~4000），而 `read` 的 max 是 16,960、`pwsh` 的 max 是 9,768。
所以省 token 的机制是三条，不是「单次更便宜」：

1. **上界**：不会一次把 1.6 万 token 灌进上下文；
2. **往返折叠**：`flow` 把 ≤12 步压成 1 次调用，省掉 N-1 整套 assistant/tool 往返；
3. **产物外置**：完整结构落 `log:` 文件，上下文只留指针，需要细节再读。

反过来说：**一个 `edit`/小 `pwsh` 能干净做完的事，走 DAH 是亏的**（29 vs 517）。

### 第 2 层：描述决策化（语义）—— 说清「什么时候该用它」

改 `dah/toolgroup.py::build_server()` 的 `dah` 描述：

**改前**（映射表，235 字符）：`DAH 确定性工具组（非LLM/零云/单块）。乱码/…→decode；报错→diagnose；算数→calc；文件→file；…`

**改后**（1,136 字符 schema / 399 tokens，仍卡 1,400/400 双预算）：

> 本地确定性内核（零云/单块）。**需要工具优先调它**：乱码/编码/压缩包→decode；报错→diagnose；
> Excel/Word/PDF 文档、JSON/CSV 数据、时区时间、图片→doc/data/time/media；算数→calc。
> 文件/文本/网络/系统/存储/报告/多步/代码/交付/设计/经验 省略action自动路由；**做不了再自己造工具**；不确定看dah_help。

为什么砍掉「词→action」映射：**enum 里已经有 31 个 action 名**，重复映射纯烧 token；
省下来的篇幅用来写「优先调它」和「做不了怎么办」这两条**决策依据**。

### 第 3 层：流程（指令）—— 全局指令里的优先级与回退阶梯

`~/.dsh/AGENTS.md` 的 §1.5 标题即口径：**「需要工具时优先调 DAH，实在不行再自己造工具」**。

- 先判断 DAH 能不能一次做完（信号表 / `dah_help query=<词>`），能就直接调，**不要先手搓三条 pwsh**；
- 它真做不了再按阶梯自造：`flow`（≤12 步）→ `code write`（备份+语法校验）→ `learn capture` 沉淀；
- 两条硬线：`ok=false` 是诚实失败，不许把失败写成完成；自造脚本只落在 CWD/DATA_DIR/workspace 内。

§10 标题改为「**要动工具时的第一顺位**」，并写明「不要再为它调路由器」（省一次白往返）。

### 第 4 层：技能目录（语义）—— 那行永远在上下文里的广告

技能 `dah-tool-group` 的 `description` 从「能力清单」改成「触发词清单 + 回退阶梯」：
`需要工具的活优先调它：乱码/编码/解压/base64、Excel/Word/PPT/PDF、JSON/CSV/YAML/SQLite、时区/cron/工作日、精确算数、系统与端口进程、HTTP 下载与接口、图片信息/EXIF、正则差异、报错归因、多步流水线。它做不了再按阶梯自己造工具（flow → code write）。`

### 第 5 层：回退阶梯（能力）—— 「自己造工具」不是重新发明轮子

| 顺序 | 手段 | 什么时候停在这一层 |
|---|---|---|
| 1 | `dah` 任意 action（31 个） | 一次调用能出结果 |
| 2 | `flow`（sub=plan/run，≤12 步） | 需要串 2~12 个确定性步骤，中间结果不必进上下文 |
| 3 | `code write` + `sys exec`/`pwsh` | 需要 DAH 没有的新算法/解析器/外部库 |
| 4 | `learn capture` + `recall search` | 造完必须沉淀，否则下次还得再造一遍 |

---

## 5. 怎么验证（重启 DSH 之后跑这条）

### 5.0 已实测的生效时序（2026-11-21 21:2x，未重启）

改完配置后**同一个会话的下一次请求**，`request/header.tools` 里就出现了 `mcp__dah__dah` / `dah_help`
（该请求 123 个工具 = 67 基础 + 54 已披露 MCP + 2 DAH）。**可见性无需重启即生效**（插件每次装配重算）。

度量脚本随即把本会话记为 `mode=group`：
`会话形态：group 1 个 · legacy 0 个 · hidden 47 个`、`分组模式工具在工具表里的会话：1/48`——
**基线是 0/48，这是历史上第一个分组模式可见的会话**。随后真实发起一次调用并通过：

```
DAH[help] ok 0.0s budget=600
结论：DAH 工具组 20 个 action（筛=分组索引，命中 20）
```

注意那句 **「20 个 action」**：DSH 里跑的 MCP server 进程还是**旧代码**（v0.7 的 20 action），
说明工具描述与 schema 属于**握手期缓存**，必须重启 DSH 才会换成 31 action / 1,136 字符的新版本。
可见性靠插件实时重算，描述靠进程重启 —— 两者时序不同，别混为一谈。

> 重启后判据：`help` 应报 **31 个 action**；`mcp__dah__dah.description` 应含
> 「需要工具优先调它」与「做不了再自己造工具」。

### 5.1 复验命令

```powershell
<slm2-root>\.venv\Scripts\python.exe scripts\bench_dsh_usage.py --split 2026-11-22 --detail
```

判定标准（写死，避免自我安慰）：

| 检查项 | 通过线 | 说明 |
|---|---|---|
| `sessions_group_visible_pct` | **100%** | 新会话里 `mcp__dah__dah` 必须在工具表；否则配置未生效/未重启 |
| `mode_counts.group` | ≥ 新增会话数 | 形态判定 |
| `coverage_strict_pct`（T1 召回） | **≥ 60%** 且**不再接近 0** | **唯一门禁项**：「内建做不到的活」里六成以上交给 DAH = 它真的被想起来了 |
| `coverage_t1_pct` | 观察项 | 宽口径含 `error/calc/net`，误命中多，不作门禁 |
| `t2_over_use`（T2 覆盖） | **观察项，不设线** | 新口径下「内建等价的活由 DAH 接手」属预期行为；只看有没有**空转**（同一 action 反复重试、结果没用上） |
| `dah_share_pct_of_tool_calls` | 观察项 | 整体占比。异常飙高（例如 >40%）时才需要回头看是不是把所有小事都塞过去了 |
| `activation_mentions_dah` | 不再增长 | 已常驻却还去激活 = 指令没读到位 |

**为什么只设一个门禁**：口径是「优先调它」，再给 T2 设上限会自相矛盾（见 §7 的口径演进）。
`--gate 0.60` 因此只对 **T1 严格口径**生效（低于阈值退出码 1）。

**如果重启后可见性 100% 但覆盖仍低**，说明瓶颈从「看不见」变成「选择偏好」，
下一步该做的是**失败反射**（在工具结果里注入一行提示，例如 `read` 编码失败后提示 `dah(decode)`），
而不是继续堆提示词。这条留在 roadmap，未实装（需要 DSH 插件 hook，且未运行验证前不发布）。

---

## 6. 口径演进（重要：两轮修正，别按旧文档理解）

| 时间 | 口径 | 触发 |
|---|---|---|
| 2026-11-21 21:3x | 「**内建优先，卡住再用它**」；`t2_over_use` 作负向指标 | 担心「教会调用」变成「什么都塞给它」 |
| **2026-11-21 22:2x（现行）** | 「**需要工具时优先调 DAH；它做不了，再自己造工具**」；T2 降级为观察项 | 用户口径：优先考虑调用这个工具组，实在不行再尝试自己创造工具 |

现行口径的三条判据：

1. **需要工具 → 先看 DAH 能不能一次做完**；能就调它，不要先手搓命令。
2. **它做不了 → 自己造工具**（`flow` 组合 → `code write` 脚本 → `learn capture` 沉淀）。
3. **不许把「做不了」写成「做完了」**：`ok=false` 必须照「下一步」补参数、换 action 或降级自造，并说明。

代价（诚实写在前面）：一次 `dah` 调用约 **50~250 tokens**，读一个文本文件这类活比内建 `read`（≈20 tokens）
贵 5~10 倍；`pinned` 另有 **+399 tokens/请求**常驻成本。这是**产品取舍**（优先保证「想得到、调得到」），
不是「技术上更省」。所以度量里保留 `dah_share_pct_of_tool_calls` 与 `t2_over_use` 供随时回看，
但**不再把它们做成 KPI**。

---

## 7. 诚实边界

- **机会窗口是启发式正则**，不是人工标注：`error/calc/net` 明确会误命中（例：「CPU 占比」「系统不崩溃」），
  所以门禁用严格口径；严格口径本身也可能多算或少算 1~2 个。
- **基线不可回溯**：48 个会话是改动前的历史快照，`dsh_usage_baseline.json` 存档；后续只能靠 `--split` 做前后对照。
- **样本量由用户决定**：改完不产生新会话，就没有新数据；48 个会话里 23 个严格机会属于小样本，结论方向可信、精度有限。
- **只覆盖本机**：路径取自 `$DSH_HOME`（默认 `~/.dsh`），换机器要重跑基线。
- **不能证明因果**：本轮改的是「可见性 + 描述 + 指令 + 技能」四处，虽然主因有结构证据（可见 0/48），
  但严格因果需要单变量 A/B，实际操作成本过高，故采用「一次改到位 + 前后对照」。
- **口径是用户的产品决策，不是模型的技术判断**：本文件只负责把口径**写准、测准、可回滚**；
  若日后觉得「小事也走 DAH 太贵」，按 §6 的表改回「内建优先」即可，度量脚本不用动（字段名保留）。

---

## 8. 回滚

```powershell
# 方案 A（推荐）：删掉 cordis.patch.yml 里 mcp-lazy-manager 覆盖段 → 重启 DSH，恢复懒加载
# 方案 B：把 pinned 改成 false → 重启 DSH（保留描述/关键词覆盖）
# 回到 23 工具模式（与适配层无关，仅供对照）：
python scripts\install_mcp.py --mode full     # 然后重启 DSH
```

`dah/toolgroup.py` 的描述与 schema 改动只集中在 `build_server()` 里的两段字符串（`dah` 与 `dah_help` 的
description），改回旧文本即回到 1,179/398；该改动与适配层（配置/指令/技能）**互相独立**，可单独回退。
改回「内建优先」口径需要同时改四处：`build_server()` 描述、`AGENTS.md` §1.5/§10、技能 `description`、
`profiles.json` + `cordis.patch.yml` 的广告词（否则各处口径互相抵消）。

## 9. 相关文件

| 文件 | 作用 |
|---|---|
| `scripts/bench_dsh_usage.py` | 调用率度量（只读会话日志；`--json/--detail/--split/--gate/--out`） |
| `data/bench/dsh_usage.json` | 最近一次度量结果 |
| `data/bench/dsh_usage_baseline.json` | 改动前基线快照 |
| `tests/test_dsh_adoption.py` | 11 条守护：描述「优先调它 + 造工具回退」、schema 预算、pinned 生效、度量口径 |
| `dah/toolgroup.py` | `build_server()` 里的工具描述（唯一权威文本） |
| `dah/freshness.py` | 进程 vs 磁盘的**新鲜度判据**（基线=进程启动时刻 + 源码指纹）；见 §11 |
| `data/audit_live_version.py` | **外部**漂移审计：算磁盘指纹、读账本里各 pid 报的指纹比对（不依赖进程自查） |
| `tests/test_live_version.py` | 12 条守护：基线==启动 / 包导入即初始化 / 指纹稳定且敏感 / 账本带 `fp`+`pid` / 判据自检 |
| `~/.dsh/profiles/desktop/cordis.patch.yml` | `pinned: true` 常驻配置 + 目录广告词 |
| `~/.dsh/AGENTS.md` §1.5 / §10 | 优先级 + 回退阶梯 + 信号→action 全表 |
| `~/.dsh/skills/dah-tool-group/SKILL.md` | 技能目录描述 + 详细用法 |

## 10. 第 23 轮补充：口径切分 + 提示面成本（2026-11-24）

### 10.1 先切分，再看数：1.96% 是全历史口径，不能当当前健康度

本文第 3 节的证据（48 个会话 DAH 不可见、全量历史只有 2 次激活提到 dah、T1 召回 1.96%）
是 **2026-11-21 19:00 之前** 的样本。第 23 轮复测（`scripts/bench_dsh_usage.py`）：

```
[全部]   会话 52 · 工具调用 21,522 · dah 调用 20 次 (0.09%)
         会话形态：group 4 · legacy 0 · hidden 48      ← 48 个全是 pinning 之前的历史会话
         T1 宽口径 51 个机会，覆盖 1 → 1.96%（其中不可见会话 0/49 = 0%）
[--since 2026-11-22]
         会话 4 · group 3 · hidden 1 → 分组模式可见率 3/4 = 75%
```

**结论修正**：可见性（第 1 层那个杠杆）**已经修好了**；剩下 48 个 hidden 是历史残留，
不是坏配置。所以：

- 读调用率必须先 `--since` 切分，否则会把「历史 + 现状」混成一个数；
- 现在真正的问题从「调不到」变成「想到了没有」——那属于提示面（§10）与技能口径的活；
- `--since` 窗口里 T1 机会 = 0，样本太小，**本轮无法给出「修好提示面后召回有没有提升」的结论**。

### 10.2 提示面成本：9,940 字符/请求，其中 40% 是 DAH

新增 `data/audit_prompt_surface.py`（字符精确 / token 估算双口径）：

```
压缩前：AGENTS.md 19,084 字符 ≈ 11,424 tokens；§10 独占 7,737 字符（40%）
        DAH 专属常驻面（§1.5+§10）= 9,940 字符 ≈ 4,862 tokens/请求
        召回覆盖 30/31（漏 bridge）
压缩后：§10 2,777 字符；DAH 专属常驻面 4,979 字符 ≈ 2,433 tokens/请求
        召回覆盖 31/31
```

省下的是**输入侧前缀成本**（每轮都发），方向可靠；绝对值是估算，缓存命中会打折。
压缩不靠删信息：APK/ELF/arsc/dex 的长参数表改由两条按需路径承接 ——
`dah_help query=<词>`（60~200 tokens/次）与 [DAH_DISPATCH.md](DAH_DISPATCH.md)（离线全表，不进上下文）。

### 10.3 这条适配层的新纪律

**常驻提示里只放「信号 → action」一行一条；子命令与参数面一律按需查。**
理由不是省字，而是本文第 3 节那条实测：长表写过之后 0 次自然调用 —— 它的边际收益
接近 0，成本却每轮都付。防回涨由 `tests/test_prompt_budget.py`（§10 ≤3,200 字符、
31 个 action 必须都被点名）与 `tests/test_dispatch_doc.py`（离线全表 == 生成器输出）守着，
验收脚本的 `prompt_budget` / `dispatch_doc` 两项已进 `hard_names`。

## 11. 第 30 轮补充：适配层改完没重启 = 白改（2026-11-24）

### 11.1 实测事实

| 项 | 值 |
|---|---|
| `python -m dah.toolgroup` 进程启动 | 2026-11-23 **19:24:06**（pid 24504 / 24552） |
| `dah/` 源码最后一次改动 | 2026-11-24 **01:18:01**（`dah/kit/flowops.py`） |
| 同一句话问两遍：`dah_help query=apk` | 活的 MCP 进程：**1 行**（`decode` 的 action 级说明）<br>新代码（进程内）：**17 行**子命令明细，命中 21/44 个 apk 子命令 + `要点（decode）` |
| `capability` | 活的 MCP 进程：**没有**「代码状态」这一行<br>新代码：第一条 `代码状态：进程与磁盘一致 fp=…（115 个源文件）` |

也就是说：第 23~29 轮的适配改进（legacy 44 子命令进注册表、help 前缀命中、族级要点、
flow 变量路径修正、`text table` 呈现修正、可见性审计…）**对模型全部不可见**，
而工具照常返回 `ok`。**适配层越改得多，这个坑越贵**：模型不是"用错了"，是**根本没被给到**。

### 11.2 为什么第 20 轮的检测器没报

| # | 缺陷 | 机制 |
|---|---|---|
| 1 | 基线晚记 | `freshness` 懒加载（`_act_capability` 里才 import）→ 基线 = "第一次调用那一刻磁盘最新 mtime"；首次调用发生在改完之后时，`stale` 永远 false |
| 2 | 检测器被自己的漂移吃掉 | 报告漂移的代码就在 `toolgroup.py` 里；漂移的正是它时，那段代码在进程里不存在 → 一个字都不提示 |

### 11.3 现在的三层判据

| 层 | 位置 | 作用 |
|---|---|---|
| 1 | `dah/__init__.py` 的 `STARTED_AT` + **主动** import `freshness` | 基线 == 进程启动时刻，堵住假阴性 1 |
| 2 | `freshness.status()`：mtime 比基线新 **或** 源码指纹不一致 | 多一条独立判据（文件被换掉但 mtime 没变也抓得到） |
| 3 | 账本每行 `fp` + `pid`；`data/audit_live_version.py` 外部比对 | 不依赖被测进程的代码，堵住假阴性 2 |

`fp` = `sha1(排序后的 相对路径+字节数+mtime)` 前 12 位；`capability` 把它放在**第一条关键信息**
（原来追加在末尾，budget 一紧就被裁）。

### 11.4 复验时序（改完 DAH 源码之后）

```powershell
# 1) 改完先验逻辑（别拿 MCP 调用当证据：它可能还是旧代码）
<slm2-root>\.venv\Scripts\python.exe -m pytest tests -o addopts="" -q
# 2) 重启 DSH 之前，审计应该"报漂移"（说明判据有效，而不是哑巴）
<slm2-root>\.venv\Scripts\python.exe data\audit_live_version.py     # 期望 exit 1 + 点名旧进程
# 3) 重启 DSH，随便调一次 mcp__dah__dah，再跑一遍
<slm2-root>\.venv\Scripts\python.exe data\audit_live_version.py     # 期望 exit 0 + "一致"
```

退出码：`0`=一致、`1`=漂移、`2`=没有可判定证据（账本空/窗口内无调用）。
`--selftest` 只验判据（5 条），可以在 CI/验收里跑（已进 `scripts/acceptance_v02.py` 第 18 项）。

### 11.5 诚实边界

- 指纹是「相对路径+字节数+mtime」不是内容哈希：改内容但字节数相同、mtime 又没变时不会变。
- 只覆盖**被调用过**的进程：起好了没人调的进程不出现在账本里，「一致」不覆盖它们。
- 无 `pid` 的旧格式行只能整桶判漂移（4,631 行里混着审计脚本与 MCP 调用，无法回溯区分）。
- **第 30 轮没有重启 DSH**：常驻进程仍在旧代码上；§11.1 那张表就是重启前的真实状态。
- 本机有两个 `python -m dah.toolgroup`（`<slm2-root>\.venv` 与 `<python-dir>` 各一份），原因未查。
