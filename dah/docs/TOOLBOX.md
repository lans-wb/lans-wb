# DAH 工具箱（v1.0）：31 个 action、家族层架构、维护与扩展手册

> **读者**：① 以后要维护/扩展这个工具箱的人 ② 要判断「DAH 这些能力能不能信」的模型与评审。
> **结论先行**：v1.0 把能力从「20 个 action 硬编码在 `toolgroup.py`」重构成「**1 个注册表 + 11 个能力家族 + 20 个老 action 原样保留**」。
> MCP 侧仍是 **2 个工具**（`dah` / `dah_help`），schema 受硬预算 **≤1,400 字符 / ≤400 est_token** 约束（由测试守住）。
> ✅ **达标状态（实测 2026-11-21，`data/bench/kit.json`）**：31 action / 2 工具，
> `json.dumps(tool_specs())` = **1,136 字符 / 399 est_token**（预算 1,400/400，双项达标；紧凑口径 **1,052 / 375**），
> **enum 31/31 与 `ACTIONS` 完全一致**。做法是把 `dah` 工具描述重写成「信号→action」的精简版 + 压缩参数描述。
> 家族层代码在 `dah/kit/`，代码契约见 [KIT_CONTRACT.md](KIT_CONTRACT.md)（冻结版），实测数字见 [BENCH.md](BENCH.md)。
> 核对日期：**2026-11-21**（子命令/关键词以当时代码为准，落地状态请随时用 §3.4 的命令自查）。

---

## 1. 为什么要有 kit（先讲清代价）

### 1.1 v0.7 的 6 处漂移

v0.7 的 20 个 action 是**手写散落**在 `dah/toolgroup.py` 里的，同一个能力要在 6 个地方各写一遍：

| # | 位置 | 内容 |
|---|---|---|
| 1 | `ACTIONS` | action 名元组（schema enum 用） |
| 2 | `ACTION_DOC` | `args` / `when` / `example`（help 用） |
| 3 | `_KEYWORDS` | 路由关键词与权重（自动路由用） |
| 4 | `HANDLERS` | action → handler 映射（分发用） |
| 5 | `HELP_GROUPS` | help 分组布局 |
| 6 | 测试 | 再按上面 5 份各断言一遍 |

加一个能力的真实代价：**改 6 处，漏 1 处就出现「schema 里有、路由不知道、help 不显示」的静默漂移**。
漂移不会报错，只会让模型调用一个"看起来存在但实际路由不到"的能力。

### 1.2 v1.0 的解法：单一事实来源（SSOT）

一个能力 = **一个家族模块里的一个 `Spec` 对象**（`dah/kit/spec.py`）：

```python
SPEC = Spec(
    name="file", subs=(Sub("read", "读文本文件", "path, start?, lines?"), ...),
    when="文件读写/列目录/搜索/复制移动删除/打包",
    args="path?, content?, dest?, pattern?, query?, depth?",
    example='{"action":"file","params":{"sub":"read","path":"README.md","lines":40}}',
    keywords={"读文件": 3, "写文件": 3, ...},
    module=__name__, cost="fast", safety=("fs:read", "fs:write", "fs:delete"),
)
```

**schema enum、`dah_help` 目录、自动路由关键词、`capability` 报告、help 分组**全部由 `Registry` 派生
（`toolgroup.py` 里是 `ACTIONS = _LEGACY_ACTIONS + tuple(kit.ACTIONS_EXT)` 这种 merge，不再手写第二份）：

| 派生视图 | 来源 | toolgroup 端 |
|---|---|---|
| action 列表 / schema enum | `REGISTRY.names()` → `ACTIONS_EXT` | `ACTIONS = _LEGACY_ACTIONS + kit.ACTIONS_EXT` |
| help 文档行 | `REGISTRY.docs()` → `DOC_EXT` | `ACTION_DOC.update(kit.DOC_EXT)` |
| 路由关键词 | `REGISTRY.keywords()` → `KEYWORDS_EXT` | `_KEYWORDS.update(kit.KEYWORDS_EXT)` |
| 分发 handler | `REGISTRY.handlers` → `HANDLERS_EXT` | `HANDLERS.update(...)` |
| help 分组 | `REGISTRY.groups(GROUP_LAYOUT)` → `GROUPS_EXT` | `HELP_GROUPS = 老布局 + kit.GROUPS_EXT` |

**自检把漂移变成错误**：`Registry.validate()` 会抓 ①action 重名 ②子命令重复 ③`when`/`args` 超长
④`example` 不是合法 JSON 或 action 字段不符 ⑤关键词权重不在 {1,2,3} ⑥**同一关键词+同一权重跨家族撞车**
（这是路由歧义源，必须修）。跑法见 §3.4。

### 1.3 token 经济学：31 个 action 仍是 2 个工具

- 注入成本**只算一次**：schema 常驻部分受硬预算 **≤1,400 字符 / ≤400 est_token** 约束，`Registry` 加家族只加 enum 里的一个短词。
- 单次调用成本才是主项：不用的家族**不产生任何调用成本**；用的那一次只带自己家族的 sub 与参数。
- 因此「31 个 action」与「省 token」不冲突——**决定账单的是每次调用的输出块，不是 action 个数**。
- **当前状态（实测 2026-11-21）**：`ACTIONS = 31`、工具数 = 2、schema = **1,136 字符 / 399 est_token**
  （预算 1,400 / 400，两项达标，token 余量 1；紧凑口径 1,052 字符 / 375 est_token）。
  action 从 20 涨到 31 而 schema 只从 1,009/363 涨到 1,136/399，原因是 `dah` 描述被压成「信号→action」短表、参数描述同步压缩。
  明细复算口径见 [BENCH.md](BENCH.md) §12。

---

## 2. 架构

### 2.1 一张图

```
用户 / 模型（DSH：mcp__dah__dah）
  │  {"action":"file","task":"…","params":{"sub":"read","path":"README.md"}}
  ▼
toolgroup.dispatch()                     ← 老壳子：budget 夹取、单块文本、明细落盘、交叉提示
  ├─ classify(task) → action             ← 关键词 = 老 _KEYWORDS + kit.KEYWORDS_EXT
  ├─ if action in HANDLERS(老 20)  → 直接调老 handler（v0.7 行为原样）
  └─ else → kit.call(action, …)          ← kit/__init__.py
              ▼
        kit.spec.Registry.call(name, task, params, budget)
          ├─ spec.resolve_sub(空→默认 / 别名→canonical)
          ├─ 未知 action  → ok=false + difflib 近似候选
          ├─ 未知 sub     → ok=false + 可用 sub + difflib 近似候选
          ├─ handler(sub, task, params, budget)   ← <family>.run
          └─ 任何异常     → 可读 fail（绝不炸协议层）
              ▼
        normalize_payload()  → 标准 payload {ok, conclusion, key, evidence, next, data}
              ▼
        toolgroup 收尾：_fit_text 预算裁剪 → 单块 envelope → data/toolgroup_logs/*.json
```

### 2.2 四层分离

| 层 | 文件 | 职责 | 谁拥有 |
|---|---|---|---|
| **元数据** | `dah/kit/spec.py` | `Spec`/`Sub`/`Registry`、派生视图、跨家族校验 | 内核（Lead） |
| **实现** | `dah/kit/<family>.py` | 模块级 `SPEC` + `run(sub, task, params, budget)` | 各家族作者 |
| **安全** | `dah/kit/safety.py`、`dah/kit/proc.py` | 允许根/回收站/脱敏/SSRF/进程白名单 | 内核（Lead） |
| **结果** | `dah/kit/result.py`、`optdep.py` | `R.ok/R.fail`、`R.table`、数字格式化、可选依赖探测与降级 | 内核（Lead） |

家族**只写实现**，不碰 schema、不碰路由、不碰安全策略——这是「加能力不改 schema」的结构性保证。

### 2.3 装配、懒加载与降级

- `FAMILY_MODULES = (fsops, textops, dataops, netops, sysinfo, timeops, mediaops, docops, storeops, reportops, flowops)`，
  `REGISTRY.load()` **逐个 import，缺一个只记进 `missing`，不阻断其它家族** → 支持分批落地、随时自检。
- 家族模块**import 期零 I/O、零网络、零大文件读取**（重活放 handler），所以加载很快且可预测。
- 核心**纯 stdlib**；PIL / PyYAML / numpy / openpyxl / docx / pptx / matplotlib / lxml 只做加速或增强，
  缺失时**降级**而非报错（见 §7 对照表）。探测入口：`dah/kit/optdep.py`。

---

## 3. 31 个 action 全景

### 3.1 老 20 个（v0.7 原样保留，能力与边界见 [TOOLGROUP.md](TOOLGROUP.md)）

| action | 用途 | 成本（定性） |
|---|---|---|
| `help` | action 目录 / `query` 过滤 / `query=<家族>` 看子命令 | fast |
| `deliver` | 一句话交付项目（规格→计划→生成→门禁→报告） | slow（长任务） |
| `verify` | 项目门禁/状态复验 | medium |
| `diagnose` | 报错归因（假设排序 + 最小诊断集 + 下一个探针） | fast |
| `reason` | 多准则决策/规格评审/风险登记 | fast |
| `think` | 推理步骤逐条展开（非 LLM 生发） | fast |
| `research` | 资料检索（本地 RAG + 联网，带引用与缺口） | medium |
| `spec` | 需求澄清 / 规格确认书 / 任务 DAG | fast |
| `design` | 设计系统（配色/字体/版式/UX 规则） | fast |
| `vision` | 截图与视觉评审 | medium |
| `computer` | 本机屏幕/窗口/键鼠 | medium |
| `recall` | 查经验/教训 | fast |
| `context` | 事实账本 + 上下文重建（build/resume/boost） | fast |
| `bigproject` | 大项目状态/续跑/影响面/规模/改名 | medium |
| `code` | 代码读写/结构解释/检索/跑测试 | medium |
| `calc` | Decimal 精确计算 | fast |
| `decode` | 解包/解码/编码识别/二进制与加壳取证 | medium |
| `learn` | 经验沉淀 + 自有经验 RAG | medium |
| `capability` | 能力边界 | fast |
| `bridge` | sidecar（slm/guard/pc）可用性 | fast |

> 「成本（定性）」是量级提示，不是实测值；实测延迟/Token 统一放 [BENCH.md](BENCH.md)。

### 3.2 新 11 个家族（`dah/kit/`）

| 家族（action） | 模块 | 子命令数 | 成本 | 安全标签 | 典型依赖 |
|---|---|---|---|---|---|
| `file` 文件系统 | `fsops.py` | 16 | fast | fs:read / fs:write / fs:delete | stdlib |
| `text` 文本处理 | `textops.py` | 10 | fast | 无（纯内存） | stdlib |
| `data` 结构化数据 | `dataops.py` | 9 | fast | fs:read | stdlib（yaml 可选增强） |
| `net` HTTP/网页 | `netops.py` | 7 | medium | net:http | stdlib（urllib） |
| `sys` 系统 | `sysinfo.py` | 9 | fast | sys:info / proc:spawn / clipboard | stdlib |
| `time` 时间 | `timeops.py` | 7 | fast | 无 | stdlib（zoneinfo） |
| `media` 图片/图表 | `mediaops.py` | 8 | medium | media:decode / fs:write | stdlib；PIL 增强 |
| `doc` Office/PDF | `docops.py` | 8 | medium | doc:read / fs:write | stdlib（zip+XML）；openpyxl 等增强 |
| `store` 键值/队列 | `storeops.py` | 8 | fast | state:write | stdlib（sqlite3） |
| `report` 报告组装 | `reportops.py` | 6 | fast | 无 | stdlib |
| `flow` 编排 | `flowops.py` | 3 | slow | proc:spawn（间接） | stdlib |

### 3.3 各家族子命令（契约设计值，核对 2026-11-21）

| 家族 | 子命令（第一个是默认，**默认子命令只读/幂等**） |
|---|---|
| `file` | `read` `write` `append` `list` `tree` `glob` `search` `stat` `hash` `copy` `move` `delete` `mkdir` `replace` `zip` `compare` |
| `text` | `stats` `diff` `regex` `replace` `extract` `lines` `wrap` `encode` `template` `table` |
| `data` | `json` `csv` `yaml` `toml` `sqlite` `convert` `schema` `validate` `query` |
| `net` | `get` `post` `head` `download` `html` `links` `api` |
| `sys` | `info` `disk` `mem` `proc` `port` `env` `which` `exec` `clip` |
| `time` | `now` `parse` `format` `diff` `add` `cron` `range` |
| `media` | `info` `exif` `convert` `resize` `crop` `palette` `chart` `hash` |
| `doc` | `docx` `xlsx` `pptx` `pdf` `write-xlsx` `write-docx` `md2html` `convert` |
| `store` | `get` `set` `del` `list` `queue` `counter` `stats` `clear` |
| `report` | `render` `table` `report` `readme` `changelog` `outline` |
| `flow` | `plan` `run` `batch` |

合计 **92 个子命令**（16+10+9+8+9+7+8+8+8+6+3）。

> **v1.3 起全库口径（2026-11-24 第 23/24 轮纠正）**：31 个 action 共 **178 个已声明子命令**
> = 上面 11 家族的 **92** 个 + legacy 的 **86** 个（`decode` 44 / `code` 13 / `context` 8 / `bigproject` 5 / `learn` 6 / `spec` 4 / `recall` 2 / `vision` 4）。
> 这 86 个此前只有实现、没有声明，所以 `dah_help query=apk|code|context` 查不到、
> 参数面提示也接不上（`kit.track` 按声明判断，声明为空就只能沉默）；
> 现已全部进注册表（`dah/kit/legacy.py`），由 `tests/test_legacy_subs.py` +
> `tests/test_legacy_subs_drift.py`（AST 双向核对）守漂移。
> 旧口径「101 = 92 + 上一轮新增 9」与「136 = 92 + decode 44」都只覆盖了一部分 —— 原句保留如下以便对照：
> 31 个 action 共 **101 个子命令** = 上面 11 家族的 **92** 个
> ＋ 挂在老 action 下新增的 **9** 个（`decode` 的 6 个 ELF、`code` 的 `apply`/`lint`、`context` 的 `round`）。
> 逐项核对（v1.3）：`decode` **44**（基础 14 / APK 21 / ELF 9）、`code` **13**、`context` **8**、
> `bigproject` **5**、`learn` **6**、`spec` **4**、`recall` **2**、`vision` **4**；`computer` 未声明
> （它的「sub」是 pc sidecar 工具名，运行时才可知）。
> 新能力全部是**已有 action 的子命令**，所以常驻 schema 不变（仍 **1,136 字符 / 399 tokens**，31 action）。

### 3.4 核对命令（落地状态随时会变，**以命令输出为准**）

```powershell
cd <repo-root>
# 注册表总览：家族数 / 子命令数 / 关键词数 / 未落地模块 / SPEC 校验
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check

# 机器可读（bench / 验收脚本用）
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check --json

# 每个家族默认子命令空参冒烟（不抛异常 + payload 形状合法）
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check --smoke

# capability 行（一行一个家族）
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check --caps
```

> 家族是**分批落地**的：`check` 允许 `missing`（未落地的模块名会被列出来），只有 SPEC 错误/冒烟形状错才 `exit 1`。
> 核对当日实测：**11 个家族 / 92 个子命令 / 196 个路由关键词全部落地，SPEC 校验通过**（与本文 §3.3 的 92 一致）。
> 这个数字随落地进度变化，**不要抄进结论，跑命令**。
> `--smoke` 对空参调用显示 `fail` 是**预期行为**（缺参就诚实失败），它验证的是「不抛异常 + payload 形状合法」。

---

## 4. 安全模型（能力全但不越权）

### 4.1 原则

1. **写只能落在允许根内**：`CWD`（`<repo-root>`）与 `DATA_DIR`（`<repo-root>\data`），由 `safety.roots()` 给出；
   其它路径一律 `ok=false`（`safety.resolve_write` 拒绝）。
2. **删除进回收站**：`safety.trash()`，不用 `os.remove`/`shutil.rmtree`；`file.delete` 还要 `confirm=true`，单次 ≤200 个。
3. **联网只有 `net` 家族**：`safety.check_url()` 校验后走 `urllib`，带超时与大小上限；其它家族要取网页必须走 `flow` 组合 `net`。
4. **子进程只能走 `proc.run()`**：白名单 + 黑名单 + 超时 + 输出上限，禁 `shell=True`。
5. **输出默认脱敏**：`safety.redact()` 处理私钥/sk-/ghp_ 等凭据模式；`safety.mask_value()` 打码敏感值。
6. **不认识就拒绝**：`safety.deny_reason()` 统一给"为什么被拒"的可读理由，绝不静默放行。

### 4.2 拒绝清单（`safety.py` 常量）

| 常量 | 规模 | 作用 |
|---|---|---|
| `DENY_DIR_PARTS` | 15 条 | 拒读敏感目录（`/.ssh/`、`/.gnupg/`、`/.aws/`、`/.kube/`、`/.docker/`、`/windows/system32/config`、`/windows/ntds`、浏览器凭据目录等） |
| `DENY_FILE_NAMES` | 15 个 | 拒读敏感文件名（`id_rsa`、`id_ed25519`、`.env.local`、`sam`、`system`、`security`、`ntds.dit`、`logins.json`、`key4.db`…） |
| `METADATA_HOSTS` | 5 个 | 硬拒云 metadata 地址（`169.254.169.254` 系/`metadata.google.internal`/`metadata.azure.com`/`instance-data`/`metadata`）——SSRF 防护 |
| `EXEC_ALLOW` | **90** 个 | 可执行命令白名单（`python`、`git`、`node`、`npm`、`cargo`、`pytest`、`dir`、`findstr`…） |
| `EXEC_DENY_EXES` | **47** 个 | 显式黑名单（`cmd`、`powershell`、`bash`、`curl`、`sudo`、`reg`、`schtasks`、`certutil`、`bitsadmin`、`wscript`…） |
| `EXEC_DENY_PATTERNS` | 14 条 | 危险参数模式（`rm -rf`、`| sh`、`; rm`、`mkfs.`、`invoke-expression`、`downloadstring`…） |
| `ENV_ALLOW` | **31** 个 | 子进程只继承白名单环境变量（`PATH`/`SYSTEMROOT`/`TEMP`/`PYTHONPATH`…），不泄露业务密钥 |
| `REDACT_PATTERNS` | 4 组 | 私钥块、`sk-*`、`ghp_*` 等凭据的脱敏正则 |

### 4.3 大小与超时上限（`MAX_*` 全表）

| 常量 | 值 | 含义 |
|---|---|---|
| `safety.MAX_READ_BYTES` | 8,388,608（8 MB） | 单文件读取上限；超了截断并提示 |
| `safety.MAX_WRITE_BYTES` | 33,554,432（32 MB） | 单次写入上限 |
| `safety.MAX_NET_BYTES` | 8,388,608（8 MB） | HTTP 响应体上限 |
| `safety.MAX_TEXT_CHARS` | 400,000 | 文本处理家族单次字符上限 |
| `safety.MAX_PROC_BYTES` | 200,000 | 子进程输出保留上限 |
| `safety.MAX_LIST_ENTRIES` | 5,000 | 目录/搜索条目上限（防遍历整盘） |
| `proc.DEFAULT_TIMEOUT` | 30.0 s | 子进程默认超时 |
| `proc.MAX_TIMEOUT` | 120.0 s | 子进程超时硬上限 |
| `proc.MAX_OUTPUT_BYTES` | 200,000 | 子进程输出截断阈值 |

> 校验入口：`safety.clamp_int` / `safety.clamp_bytes`（把模型给的数值夹到合法区间，而不是相信它）。

---

## 5. 性能与 token

### 5.1 成本分级（`Spec.cost`）

- `fast`：纯内存或小文件操作，目标 ≤200 ms（`file`/`text`/`data`/`time`/`store`/`report`/`sys`）；
- `medium`：可能触网或解析大文件（`net`/`media`/`doc`），允许 ≤3 s；
- `slow`：多步编排（`flow`），`steps ≤12`。
- 红线（契约 §8）：handler 常规 ≤200 ms；`file.search` 深度 ≤6 且受 `MAX_LIST_ENTRIES` 止损；大结果只放 `data`。

### 5.2 每次调用的输出成本

- 一次调用 = **一块文本**（`DAH[action] …` + 结论/关键/证据/下一步/log），受 `budget_tokens`（默认 600，夹取 120~4000）裁剪；
- 裁剪顺序：先证据 → 再关键行 → 最后缩结论/下一步；`log` 行永保留；
- 完整结构落盘 `data/toolgroup_logs/`，需要细节读那个 JSON，**不要把大 JSON 塞回上下文**。
- **实测（`data/bench/kit.json`，20:26 归档，11 家族 91 子命令；22 日 00:20 复跑 92 子命令 tokens 中位 78.5 / p95 150.0）**：单次调用 tokens **中位 78.0 / p95 157.0 / max 432.0**（合计 8,302），
  超预算 **0** 条；延迟 **p50 3.53 ms / p95 20.12 ms / max 308.07 ms**。逐家族明细见 [BENCH.md](BENCH.md) §11.5。

### 5.3 flow 为什么能省 token（定性）

普通做法：模型依次发 N 次工具调用，每次都要「结果回上下文 → 模型再推理 → 发下一次」。
`flow.run` 把 N 步**放在一次工具调用内**由确定性代码执行（`steps` 之间用 `$out`/`${out.field}` 传值），
模型只看到**最终一条** envelope。省的不是"执行时间"，而是**N-1 轮往返的上下文开销与决策步数**；
每一步的明细仍在 `data` 与日志里，可追溯。

---

## 6. 如何加第 12 个家族（7 步）

以 `awesome`（模块 `awesomeops.py`，action 名 `awesome`）为例：

**① 写模块**（只碰自己的文件）

```powershell
cd <repo-root>
# 新建 dah/kit/awesomeops.py，照抄 KIT_CONTRACT.md §2 骨架：模块级 SPEC: Spec + run(sub, task, params, budget)
```

**② 写 SPEC**：`name="awesome"`、`subs=(Sub("默认子命令","说明"), …)`（**第一个必须只读/幂等**）、
`when`（≤40 字）、`args`（≤90 字）、`example`（合法 JSON，`action` 字段必须等于 name）、
`keywords`（≥5 个、至少 1 个权重 3）、`module=__name__`、`cost`、`safety`（只能用 `SAFETY_TAGS` 里的标签）。

**③ 实现 run**：`run(sub, task, params, budget)` 返回 `R.ok(...)` / `R.fail(...)`；
读文件用 `safety.resolve_read`、写用 `resolve_write`、删除用 `trash`、子进程用 `proc.run`、联网用 `check_url`。

**④ 写测试**：`tests/test_kit_awesomeops.py`，≥10 例（正常 + 缺参 + 非法输入 + 策略拒绝 + 一次真实往返），
临时文件用 `tmp_path`，**禁止写真实 `data/`**。

```powershell
# 注：test_kit_awesomeops.py 是你按上面 ①④ 新建的文件，落地后才存在这条命令
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_kit_awesomeops.py
```

**⑤ 登记家族**（这一步**找 Lead**，`kit/__init__.py` 由内核拥有）：
在 `FAMILY_MODULES` 里加 `"awesomeops"`，并视情况在 `GROUP_LAYOUT` 里归组（未列出的自动进「其他」，不会漏项）。

**⑥ 关键词防撞车**（同词同权重跨家族 = 路由歧义，`validate()` 会报错）

```powershell
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check --json   # 看 problems 里有没有「关键词撞车」
```

**⑦ 跑自检 + 补文档 + bench**

```powershell
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check --smoke   # 冒烟：不抛异常 + payload 形状合法
<slm2-root>\.venv\Scripts\python.exe -m dah.kit.check           # 总览（家族数/子命令数应 +1）
# 更新本文 §3.2/§3.3 表格，并在 BENCH.md 补该家族实测
```

---

## 7. 边界与诚实失败（声称 / 实际）

| 能力点 | 会被理解成 | 实际行为（诚实版） |
|---|---|---|
| YAML（`data yaml`） | 完整 YAML | **内置子集解析**：无锚点/多文档/复杂标签；超纲会明说"超出子集"，装了 PyYAML 才完整 |
| JPEG 转码（`media convert`） | 任意格式互转 | 无 PIL：**PNG↔BMP 无损可做**，JPEG 重编码**诚实报"需要 PIL"**；有 PIL（本机 13.0.0）才做 |
| 图片/图表 | 渲染级美术能力 | `chart` 输出 **SVG**（不依赖 matplotlib）；`info/exif/palette/hash` 纯 stdlib 可跑 |
| PDF 文本（`doc pdf`） | 什么 PDF 都能抽 | 只提**能解的文本流**；**CID 字体/扫描件**诚实报"不可提取"（不做 OCR） |
| Office（`doc docx/xlsx/pptx`） | 完整 Office 支持 | 读：zip+XML 纯 stdlib（装了 openpyxl/docx/pptx 更快更全）；写：**最小 OOXML**，Excel/Word 能打开但不是全套排版 |
| 7z / RAR | 能解包 | **只识别格式，不解包**（解包归 `decode`，且 `decode` 也只认 zip/tar 系） |
| 剪贴板（`sys clip`） | 跨平台 | **仅 Windows**；其它平台诚实失败 |
| 子进程（`sys exec`） | 任意命令 | 只跑 `EXEC_ALLOW` 白名单、拒 `EXEC_DENY_EXES`/`EXEC_DENY_PATTERNS`、超时 ≤120 s、输出 ≤200 KB |
| 联网（`net`） | 任意 URL 随便抓 | 只 http/https、响应 ≤8 MB、超时默认 15 s、**云 metadata 地址硬拒**；`download` 只能写允许根 |
| `store` | 通用数据库 | SQLite 单文件 `DATA_DIR/kit_store.db`，TTL 惰性过期、单值 ≤1 MB、`ns` 命名空间 |
| `report` | 会写内容的报告生成 | **只做组装**（模板/表格/骨架），不编内容；缺变量直接报缺哪个 |
| `flow` | 任意工作流引擎 | `steps ≤12`、确定性顺序执行、任一步失败默认停（`continue_on_error=true` 才继续）、变量只支持 `$out`/`${out.field}` |
| `sqlite`（`data`） | 可随便写库 | **默认只读**；写需 `readonly` 显式放行，且只允许 `DATA_DIR`/`CWD` 内的库 |
| PIL 等 8 个可选依赖 | 必需 | **全部可选**：缺了走内置实现或诚实失败（见下表） |

**可选依赖探测**（`optdep.probe()`；本机核对结果）：

| 依赖 | 命中模块 | 本机状态 | 缺失影响 |
|---|---|---|---|
| Pillow | `PIL` | ✅ 13.0.0 | JPEG 重编码/缩放降级或拒绝 |
| PyYAML | `yaml` | ✅ 6.0.3 | YAML 走内置子集 |
| numpy | `numpy` | ✅ 2.5.4 | 数值走纯 Python（慢些） |
| lxml | `lxml` | ✅ 6.1.3 | XML 走 `xml.etree` |
| openpyxl | `openpyxl` | ❌ 未装 | xlsx 读走内置 zip+XML |
| python-docx | `docx` | ❌ 未装 | docx 读走内置 zip+XML |
| python-pptx | `pptx` | ❌ 未装 | pptx 读走内置 zip+XML |
| matplotlib | `matplotlib` | ❌ 未装 | 图表输出 SVG 而非位图 |

> 命令：`<slm2-root>\.venv\Scripts\python.exe -c "from dah.kit import optdep; print(optdep.describe())"`。

---

## 8. 与老文档的关系

| 文档 | 定位 |
|---|---|
| **本文 `TOOLBOX.md`** | v1.0 **家族层**架构、安全模型、31 action 全景、扩展指南、能力边界 |
| [TOOLGROUP.md](TOOLGROUP.md) | v0.7 的 **20 个老 action 规格**（仍有效：参数/返回/边界细节看它，v1.0 未改这些行为） |
| [BENCH.md](BENCH.md) | **实测数字**（schema/Tokens/延迟/路由/decode 专项/kit 家族基准）——本文数字的落点 |
| [KIT_CONTRACT.md](KIT_CONTRACT.md) | 家族模块的**冻结代码契约**（骨架/安全硬规则/测试要求/性能红线） |
| [DSH.md](DSH.md) | DSH 接入（安装、`--mode group|full`、排障） |
| [**DSH_ADOPTION.md**](DSH_ADOPTION.md) | **调用率**：DSH 到底用不用它、为什么不用、怎么修、怎么复验 |

数字口径：本文写**结构性事实**（家族数、子命令、常量、上限）＋**已定稿实测**（schema 双口径、kit 基准汇总）；
逐家族明细与复算口径统一放 [BENCH.md](BENCH.md) §11.5，避免两份文档各写一套数字后漂移。
唯一尚未测量的是 **flow 多步编排的往返/Token 对比**：本文 §5.3 只做机制说明，未给数字。
