# DAH 工具组：2 个工具、31 action、单块结果、token 受限（v1.2.0）

> **结论先行**：默认接 DSH 的是**工具组**（`dah.toolgroup`）——只注册 `dah` + `dah_help` 两个工具，
> schema 从 12,590 chars ≈ 4,510 est tokens 降到 1,136 chars ≈ **399 est tokens**（**-91.2%**，预算 1,400/400 双项达标），
> 每次调用只返回**一块**文本且受 `budget_tokens`（默认 600）硬约束。
> **v1.2 的 31 个 action = 本文详述的 20 个老 action（行为原样保留）+ 11 个 kit 能力家族（`dah/kit/`，92 个子命令）**，
> 已声明子命令共 **178 个** = 11 家族 92 个 + legacy 86 个（`decode` 44，`code` 13，`context` 8，`bigproject` 5，`learn` 6，`spec` 4，`recall` 2，`vision` 4）；
> 早期口径「101 = 92 + 上一轮新增 9」从没算全 `decode` 的 44 个 —— 2026-11-24 第 23 轮
> 把它们声明进注册表并纠正此数；核对：`python data/gen_dispatch_doc.py --check`，
> 全表见 [DAH_DISPATCH.md](DAH_DISPATCH.md)（由注册表生成，不进上下文）；
> kit 家族层的架构、安全模型、扩展方式与边界见 [TOOLBOX.md](TOOLBOX.md)，本文只管老 action 的规格细节。
> 老 action 里 v0.6 加了代码/计算/经验 RAG/上下文重建，v0.7 加了解包解码与取证（`decode`）；只传 `task` 可自动路由。
> 实现：`dah/toolgroup.py`（新能力在 `dah/codeops.py`、`dah/calc.py`、`dah/experag.py`、`dah/ctxbuild.py`、
> `dah/forensic.py`、`dah/kit/`）；测试：`tests/test_toolgroup.py`；安装/回滚：`scripts/install_mcp.py`。

## 1. 为什么做工具组（token 经济学）

| 项 | `--mode full`：`dah.mcp_server` | `--mode group`：`dah.toolgroup` |
|---|---|---|
| 工具数 | 23 | **2**（`dah` + `dah_help`） |
| schema | 12,590 chars / 4,510 est tokens | **1,136 chars / 399 est tokens** |
| 每次调用返回 | 两块：`summary` 文本 + 完整 `data` JSON | **单块**文本（无 `structuredContent`） |
| 单次输出大小 | 无上限（大结果会撑上下文） | 受 `budget_tokens` 裁剪（默认 600，范围 120~4000） |
| 详细结果去哪 | 直接在返回的第二块里 | 落盘 `data/toolgroup_logs/`，结果里给 `log：` 绝对路径 |

两笔账：**① schema 常驻成本**（-4,111 tokens，**-91.2%**；action 从 16 增到 31 仍然只有 399 tokens——31 个里 11 个家族
只占 enum 里一个短词，描述走 [TOOLBOX.md](TOOLBOX.md)）；
**② 每次调用的输出成本**（11 个有等价工具的 action 合计 **10,064 → 1,509 tokens，-85.0%**，见 §8）。
工具组的取舍是"工具表极简 + 结果紧凑 + 细节落盘按需读"。

## 2. 两个工具

| 工具 | 签名 | 说明 |
|---|---|---|
| `dah` | `action: string（enum=20 个，可省略）` · `task: string` · `params: object` · `budget_tokens: integer=600` | 主入口。`action` 省略时按 `task` 自动路由 |
| `dah_help` | `query: string = ""` | action 目录，等价 `action=help` + `params.query`；`query` 可过滤 |

- 两个工具都**没有必填参数**（`required: []`）：最省事用法是只传 `task`，或只调 `dah_help`。
- DSH 侧工具前缀是 `mcp__dah__*`，即 **`mcp__dah__dah`** 与 **`mcp__dah__dah_help`**。
- `params` 支持宽松写法：`workspace`/`query`/`mode`/`sub`/`text`/`spec_path`/`changed`/`image`/
  `url`/`platform`/`assume`/`apply`/`old`/`new`/`modules`/`kind`（v0.5）＋ v0.6 新增
  `expr`/`exprs`/`labels`/`prec`/`path`/`symbol`/`content`/`anchor`/`replacement`/`target`/`args`/
  `timeout`/`overwrite`/`occurrence`/`start`/`end`/`regex`/`glob`/`keep`/`project_key`/`notes`/
  `fixes`/`max_depth`/`depth`/`limit` ＋ v0.7 新增
  `file`/`hex`/`codec`/`codecs`/`chain`/`key`/`out`/`outdir`/`extract`/`min_len`/`seed`/`data`/`deep`
  ——都可直接放在顶层，会自动并入 `params`。

## 3. 20 个 canonical action

| action | 主要参数 | 作用 |
|---|---|---|
| `help` | `query?` | action 目录与示例（= `dah_help`） |
| `deliver` | `task`/`spec_path`、`workspace?`、`assume?`、`cleanroom?`、`max_repairs?`、`kind?`、`modules?` | 一句话交付：规格→计划→生成→门禁→报告（成功后自动沉淀经验） |
| `verify` | `workspace`（必填）、`milestone?`、`cleanroom?` | 跑项目门禁/看状态（真实验收；成功后自动沉淀经验） |
| `diagnose` | `task`/`text`、`workspace?` | 报错归因：假设排序 + 最小诊断集 + 下一个探针 |
| `reason` | `mode?`、`text`、`options?`、`criteria?`、`weights?` | 多准则决策/规格评审/风险登记（确定性规则引擎） |
| `think` | `task`/`text`、`mode?`、`workspace?` | 把推理步骤逐条展开（字段转写，非 LLM 生发） |
| `research` | `task`/`question`、`queries?`、`local_only?`、`budget_chars?` | 资料检索：本地 RAG + 联网，带引用与证据缺口 |
| `spec` | `sub(intent\|clarify\|spec\|plan)`、`text?`、`answers?`、`out?`/`spec_path?`、`workspace?` | 需求澄清 / 规格确认书 / 任务 DAG |
| `design` | `query`/`task`、`platform?` | 设计系统：配色/字体/版式/UX 规则（复用 DSH 离线设计库） |
| `vision` | `sub(status\|screenshot\|review\|page)`、`image?`、`url?`、`question?` | 截图与视觉评审（无本机多模态时诚实失败） |
| `computer` | `action(pc 工具名)`、`params?`、`allow_dangerous?` | 本机屏幕/窗口/键鼠（危险动作需显式放行） |
| `recall` | `sub(lesson\|experience)`、`query?`、`task_type?`、`probe?`、`workspace?` | 查经验/教训（**只读**检索 + 预防检查项） |
| `context` | `sub(add\|search\|pack\|stats\|**build\|resume\|boost**)`、`text?`、`query?`、`workspace?`、`budget_chars?` | 跨会话事实账本 + **上下文重建包**（v0.6 新增三子命令） |
| `bigproject` | `sub(state\|resume\|impact\|scale\|rename)`、`workspace?`、`changed?`、`old?`、`new?`、`apply?` | 大项目状态/续跑/影响面/规模/改名（默认只预览） |
| **`code`** | `sub(map\|read\|explain\|search\|write\|patch\|test\|trace\|refs\|run)`、`workspace`（必填或绝对 path）、`path?`、`symbol?`、`query?`、`text?`、`tb?` | **代码读写/结构解释/检索/跑测试/修 bug 定位**（traceback 溯源、跨文件找定义与调用；工作区内，写改带备份与语法校验） |
| **`calc`** | `expr` 或 `exprs[]`、`labels?`、`prec?` | **Decimal 精确计算**（`0.1+0.2=0.3`；支持百分号与 sqrt/round/min/max/sum/pi/e） |
| **`decode`** | `sub(auto\|detect\|decode\|strings\|entropy\|xor\|hash\|archive\|bin\|pyc\|png\|pdf\|jwt\|technique\|apk\*)`、`path?`/`file?`、`text?`、`hex?`、`chain?`/`codec?`、`key?`、`out?`、`name?`、`changes?` | **解包/解码/编码识别/加壳与二进制取证**；**APK：解清单·列条目·读文件·替换·重打包·签名·校验·比对**（不破解密码、不执行被分析内容） |
| **`learn`** | `sub(capture\|search\|stats\|index\|govern\|prune)`、`task?`、`query?`、`task_type?`、`result?`、`workspace?`、`keep?` | **经验沉淀 + 自有经验 RAG**（FTS5 trigram） |
| `capability` | — | 能力边界：能/不能交付什么 |
| `bridge` | `probe?` | 本机 sidecar（slm/guard/pc）可用性 |

示例（照抄可用）：

```jsonc
{"task": "Python 的 GIL 是什么"}                                  // 自动路由 → research
{"action": "deliver", "task": "做一个命令行待办工具，JSON 存储，带增删改查"}
{"action": "verify",  "params": {"workspace": "data/projects/demo"}}
{"action": "diagnose", "task": "<把 traceback 原文贴这里>"}
{"action": "design",  "task": "SaaS 数据看板 深色"}
{"action": "bigproject", "params": {"sub": "impact", "workspace": "data/projects/demo", "changed": ["src/app.py"]}}
{"action": "code", "params": {"sub": "explain", "workspace": "data/projects/demo", "path": "main.py", "symbol": "main"}}
{"action": "calc", "params": {"expr": "12% * 300 + 0.1 + 0.2"}}
{"action": "decode", "params": {"sub": "auto", "text": "SGVsbG8sIERBSCE="}}
{"action": "decode", "params": {"sub": "archive", "path": "data/sample.zip", "out": "data/unpacked"}}
{"action": "learn", "params": {"sub": "search", "query": "导入错误"}}
{"action": "context", "params": {"sub": "build", "task": "继续上次的待办工具", "workspace": "data/projects/demo"}}
```

下面四小节说明 v0.6/v0.7 新增能力域的**参数 → 返回 → 边界**（老 action 的细节见 §5–§7 与 [DSH.md](DSH.md)）。

### 3.1 `code`：代码读写 / 结构解释 / 检索 / 跑测试 / **修 bug 定位**

`sub` 十一个：`map`（工作区地图）、`read`（读片段或按符号读）、`explain`（AST 结构解读）、
`search`（文本/正则检索，带上下文与相关性排序）、**`symbols`（多语言符号索引）**、
`write`（写文件）、`patch`（锚点替换）、`test`（跑 pytest + **结构化失败**）、
**`trace`（traceback → 帧 → 源码行）**、**`refs`（跨文件找定义/调用/引用）**、`run`（跑脚本）。

| sub | 必填 | 关键可选 | 返回要点 |
|---|---|---|---|
| `map` | `workspace` | `limit=60`、`max_depth=5` | 文件列表（path/lines/kind）、入口、类型计数；**不读全文** |
| `read` | `workspace`+`path` | `symbol`、`start`/`end`、`limit=120` | 片段文本、行范围、总行数、符号表 |
| `explain` | `workspace`+`path` | `symbol` | 签名/文档/参数/复杂度/调用/被调用样例/相关测试 |
| `search` | `workspace`+`query` | `regex`、`glob`、`lang`、`word`、`context`、`count_only`、`limit=20` | `path:line: 文本`（带 `[定义]` 标记与上下文行）、命中总数、每文件计数；**按相关性排序**（定义 > 源码 > 测试/文档） |
| `symbols` | `workspace` | `query`（名字过滤）、`lang`、`limit=30` | 符号索引：`kind`（function/class/type）、`name`、`file:line`、`signature`；Python 走 AST，其它语言正则近似（`approx`） |
| `write` | `workspace`+`path`+`content` | `overwrite=false`、`verify=true` | 字节数、创建/覆盖、备份路径、语法校验结果 |
| `patch` | `workspace`+`path`+`anchor`+`replacement` | `occurrence=0`、`verify=true` | 命中/应用数、diff 预览、备份、校验 |
| `test` | `workspace` | `target=tests`、`timeout=120`、`tb=short\|line\|long` | passed/failed/exit + **失败列表（nodeid/文件/行号/错误类型）** + 紧凑帧的**出错行与源码** |
| `trace` | `text`（traceback 原文） | `workspace`、`context=2` | 异常类型/消息、帧列表（含源码行与是否项目内）、**最内层项目帧**、异常链 |
| `refs` | `symbol` | `workspace`、`limit=12` | 定义（文件:行/类型）、调用点（含源码行）、引用的文件、相关测试、`approx` 标记 |
| `run` | `workspace`+`path` | `args[]`、`timeout=60` | exit_code、耗时、stdout/stderr 尾行 |

**修 bug 的确定性闭环**（v1.1 新增，实测有效）：
`test(tb="short")` 一次就同时给出「哪个测试挂了 + 挂在哪一行 + 源码长什么样」，
例如 `出错行 calc.py:8 in average（ZeroDivisionError：division by zero）` + `return total / len(values)`；
然后 `read` 看上下文 → `patch` 改 → `test` 复跑。**测试跑完但没过不会被报成工具失败**
（`exit_code` 有值就说明 pytest 真跑了，结论写「测试跑完但未通过」并给出失败明细）。

> `test` 的三档 `tb`：**`short`（默认）** 紧凑帧 `calc.py:8: in average`，带出错行与源码，
> 实测同一失败 `tb=line` 128 tokens / `tb=short` 157 tokens（**只多 29 tokens**，很划算）/
> `line`（每失败一行 `file:line: msg`，最省）/ `long`（标准 traceback 格式）。
> 注意这些格式**不一样**：`short` 不是 `File "x.py", line 8` 那种，用错解析器会解出 0 帧
> （v1.1 踩过，`dah/codetrace.parse_pytest_short` 专治这个）。

> `refs` 的口径：Python 走 AST（`def/class` 精确匹配算定义，`ast.Call` 命中算调用点，
> `Name`/`Attribute` 命中只在文件层记引用）；非 Python 退回词边界文本扫描并**如实标 `approx=true`**
> （会误报同名局部变量）。**不是语义分析**，别当 IDE 的 find-usages。

**`search` 的三条增强（v1.2，都是踩过坑才加的）**：
1. **按相关性排序，不按路径**——定义行 > 源码 > 测试/文档，同分按命中次数。
   旧版按字母序，`dah/` 永远压住 `tests/`，模型得自己翻；
2. **`context=N` 带上下文行**（向上/下各探 `N` 条**非空**行），模型少发一次 `read` 就少一次往返；
   实测只给 1 行时常常是空行，所以实现里会多探几行凑够 N 条；
3. **`word=true` 整词匹配**（`helper` 不再命中 `helper_x`）、**`lang="py,go"` 按后缀收窄**、
   **`count_only=true` 只回每文件计数**（"有多少处"这类问题最省 token）。
   注意 `regex=true` 时定义检测退化为「行首是定义关键字」，因为正则串没法做 `\b` 名字匹配。

**`symbols` 的边界**：Python 用 AST（精确）；JS/TS/Go/Rust/Java/C 用**保守正则**（`approx=true`，
宏/模板/嵌套定义可能漏，C 的推断尤其宽）。`kind` 只给 `function`/`class`/`type` 三种语义分类，
语言信息在 `language` 字段——早期版本把语言塞进 `kind`，得到 `js×3 / go×2` 这种混维度统计，没法用。

> 表里的 `workspace` **可以省略**——只要能按下面的规则从 `task` 文本里定位到真实路径（v0.6 末新增的自动推断）。

- **从 `task` 文本自动定位工作区**：解析优先级 `params.workspace` > 绝对 `params.path` > **从 `task` 里捞路径**
  （支持 `<绝对路径>` 绝对路径与「含扩展名的相对路径」，会在 cwd 与 `data/projects/<项目>/` 下逐级试）。
  命中时 `证据：` 会注明「工作区由任务文本里的路径推断：<root>」；**若定位到的是文件且没显式给 `sub`，默认 `sub=explain`**
  （解释该文件，而不是列目录）。实测：只传 `task="解释一下 synth12/mod_01/service.py 里的函数"`（不给 `workspace`/`sub`）
  也能直接跑，返回 `DAH[code] ok` + 文件级结构解读（该次 envelope ≈189 est tokens，随文件大小变化）。
- **`explain` 的复杂度是可读格式**：`复杂度：branches=4 loops=2 handlers=0 max_nesting=2 functions=4 lines=44（score=6）`
  （最多 6 项 + `score`；早期版本是原始 dict 打印）。
- **推断的边界**：只在能从 `task` 里**定位到真实存在的文件/目录**时生效；多个候选按固定搜索顺序取第一个命中的，不做语义猜测；
  推断不出就回 `ok=false` +「需要 params.workspace（工作区路径），或在 task/params.path 里给一个可定位的文件路径」，**不会瞎猜**。
- **路径安全**：一律先 `resolve_in_root` 校验，`..` 或逃逸工作区的绝对路径 → `ok=false`，不执行。
- **写改都带保护**：覆盖前备份到 `<workspace>/.dah_backups/<时间戳>-<文件名>`；`.py` 走 `py_compile`、`.json` 走
  `json.loads`；**校验失败不落盘/回滚原文件**。`patch` 的 `anchor` 必须唯一命中，多处命中且未指定 `occurrence`
  → `ok=false ambiguous`，文件不动。
- **诚实边界**：`explain` 是 **AST 结构化解读**（签名/文档/参数/复杂度/调用），**不是语义理解**；
  `called_by`/`tests` 是**名字匹配 best-effort**；单次读 400 行、检索命中 200 条上限；
  **非 UTF-8 源文件读/改会 `ok=false`**；**>2MB 文件 `lines=None`**；`search` 对 **>400KB 文件只搜头部**。
  子进程一律 `shell=False` + 超时（`test` 可 10~900s），输出各留尾部。

#### 3.1.1 `apply` / `lint`（v1.2 新增，实现在 `dah/codeops.py`）

`code` 的子命令从 **11 个 → 13 个**（完整列表：`map` `read` `explain` `search` `symbols` `write` `patch`
`test` `trace` `refs` `run` `apply` `lint`）。

- **`apply`**：参数 `workspace` + `diff`（unified diff 文本），可选 `dry_run` / `allow_offset`（默认 200）/ `create_new`。
  支持多文件多 hunk、**±N 行模糊对齐**、上下文不匹配时**整单失败且一个文件都不写**、写前备份 `*.bak-dah`、
  写后 `py_compile` 失败自动回滚。
  **边界**：只认 `---`/`+++`/`@@` 三段式，**不支持重命名/删除/二进制 patch/3-way merge**。
- **`lint`**：参数 `workspace` + `paths[]`（或 `path`），可选 `max_items`。
  装了 `ruff`/`flake8`/`pyflakes` 就优先用（`backend` 字段如实写用的是哪个），否则走**内置 AST 检查**
  （`backend="ast"`，并在 summary 里明确说明）。
  内置检查项：`syntax_error` / `unused_import` / `bare_except` / `mutable_default_arg` / `shadowed_builtin` /
  `todo_fixme` / `long_line` / **`undefined_name_suspect`**。
  `undefined_name_suspect` 是静态抓 NameError 类问题的保守检查：只报「函数里读取了
  既不是局部、不在外层闭包里、没在模块级定义、也不是内置名」的名字；
  有 `import *` 的文件整体不查，作用域里出现 `globals()/locals()/exec()/eval()/vars()` 就跳过该作用域，
  宁可漏报。**为什么这么保守**：第一版没有继承外层作用域，在本仓库 60 个真实文件上
  误报 **69 条（全是闭包）** —— 误报会让整个 lint 失去可信度，所以这条检查的验收标准是
  「真实代码上误报为 0」，测试里有一条直接对 `dah/` 的 20 个真文件跑回归。

```jsonc
{"action":"code","params":{"sub":"apply","workspace":"data/projects/demo","diff":"<unified diff>","dry_run":true}}
{"action":"code","params":{"sub":"lint","workspace":"data/projects/demo","paths":["main.py","src/app.py"]}}
```

### 3.2 `decode`：解包 / 解码 / 编码识别 / 二进制与加壳取证

v0.7.0 新增。**只做识别、解码、解包、取证**：不破解密码、不绕 DRM/授权、不执行被分析内容。
实现在 `dah/forensic.py`（纯标准库、零网络、确定性）。

| sub | 用途 |
|---|---|
| `auto` | **默认 sub**：有文件先识别类型，有文本先自动解码 |
| `detect` | 只识别类型/编码（zip/gzip/png/pe/elf/pyc/pdf/text…） |
| `decode` | 按 `chain`/`codec` 逐层解；**没给 codec 就回落自动识别** |
| `strings` | 提可打印串（ascii+utf16），可带 `query` 过滤 |
| `entropy` | 整体/分块熵（接近随机 → 加密/压缩/加壳的线索） |
| `xor` | 单字节 XOR 全扫候选（按可读性排序） |
| `hash` | 哈希识别（长度/字符集 → 候选）或摘要计算（md5/sha1/sha256/sha512/crc32） |
| `archive` | 压缩包：列成员/加密状态；给 `out`（或 `extract=true`）时解包 |
| `bin` | PE/ELF/Mach-O：架构/位数/入口/节表/导入/overlay/加壳启发式 |
| `pyc` | Python 字节码头（版本/magic/flags/mtime/source_size）；**不反编译** |
| `png` | PNG 结构 + 文本块 + 尾随数据（尾部是 zip/png 的线索） |
| `pdf` | PDF 版本/对象数/加密/JS/内嵌对象 |
| `jwt` | 解析 header/payload（**只解析、不校验签名**；`alg=none` 会告警） |
| `technique` | 技巧库：列出/搜索 40 条；`seed=true` 幂等写入经验库 |

**输入优先级**：`hex` > `path`/`file` > `text` > `task`。
（`task` 兜底是 v0.7.0 的修复：模型把密文直接放 `task` 也能解；若 `task` 是纯人话且解不出链，
会回 `ok=false` 并提示改传 `params.text`——**不假装成功**。）

示例（照抄可用）：

```jsonc
{"action":"decode","params":{"sub":"auto","text":"SGVsbG8sIERBSCE="}}
{"action":"decode","params":{"sub":"auto","path":"sample.bin"}}
{"action":"decode","params":{"sub":"decode","text":"<base64>","chain":"base64,gzip"}}
{"action":"decode","params":{"sub":"detect","hex":"89504e470d0a1a0a"}}
{"action":"decode","params":{"sub":"strings","path":"app.exe","query":"python","min_len":5}}
{"action":"decode","params":{"sub":"xor","hex":"1a1b1c","key":55}}
{"action":"decode","params":{"sub":"hash","text":"d41d8cd98f00b204e9800998ecf8427e"}}
{"action":"decode","params":{"sub":"archive","path":"a.zip"}}
{"action":"decode","params":{"sub":"archive","path":"a.zip","out":"data/unpacked"}}
```

**APK / 安卓二进制包（v1.1，`dah/apk/`）**：`sub` 以 `apk` 开头的 15 个子命令挂在 `decode` 下
（不新开 action，常驻 schema 一个 token 都不加）。纯 stdlib 实现，本机不需要 apktool/aapt/apksigner：

| sub | 做什么 | 关键参数 |
|---|---|---|
| `apk` | 解 `AndroidManifest.xml`：包名/版本/minSdk/targetSdk/权限/组件/application label | `path` |
| `apk-list` | 列条目（保持原顺序，可按 `pattern` 过滤） | `path`, `pattern?`, `limit?` |
| `apk-read` | 读单个条目：二进制 XML→可读 XML、文本→原文、其余→hex/strings 预览 | `path`, `name` |
| `apk-extract` | 按名字/模式解出到目录 | `path`, `out`, `names?`/`pattern?` |
| `apk-replace` | 替换条目并重建；给 XML 文本会**自动编译回二进制 XML**；默认去旧签名+页对齐 | `path`, `out`, `changes`, `strip_sig?`, `align?` |
| `apk-repack` | 无损重打包：未变更条目复用原始压缩字节，无变更时**字节级一致** | `path`, `out`, `strip_sig?`, `align?` |
| `apk-sign` | v1(JAR)+v2(APK Signing Block) 签名+对齐；首次自动生成 RSA 2048 自签名证书 | `path`, `out`, `key?`, `generate?` |
| `apk-verify` | 分别校验 v1/v2 并给证据（条目数/PKCS#7/证书/SHA-256 摘要一致） | `path` |
| `apk-diff` | 两包条目级比对（新增/缺失/内容变化） | `path`, `other` |
| `apk-arsc` | 看资源表：包名/类型分布/字符串池/条目数（不解包整个 APK） | `path` |
| `apk-arsc-find` | 搜资源条目：按 `type/key` 与**解码后的值**匹配 | `path`, `query?`, `type?` |
| `apk-arsc-patch` | **改字符串资源的值**并写回 APK（应用名/界面文案） | `path`, `out`, `key`（如 `string/app_name`）, `value` |
| `apk-dex` | 看所有 dex 的结构摘要：类/方法/字符串计数 + 类名样例 | `path`, `dex?` |
| `apk-dex-find` | 按类名/方法名搜（不区分大小写，可只给片段） | `path`, `query`, `dex?` |
| `apk-dex-methods` | 列出某个类的**全部方法与字段**（签名 + `code_off` + insns 数） | `path`, `class`, `dex?`, `limit=40` |

```jsonc
{"action":"decode","params":{"sub":"apk","path":"app.apk"}}
{"action":"decode","params":{"sub":"apk-read","path":"app.apk","name":"AndroidManifest.xml"}}
{"action":"decode","params":{"sub":"apk-replace","path":"app.apk","out":"mod.apk",
                             "changes":{"assets/x.json":"{\"a\":1}"}}}
{"action":"decode","params":{"sub":"apk-sign","path":"mod.apk","out":"signed.apk"}}
{"action":"decode","params":{"sub":"apk-verify","path":"signed.apk"}}
```

**改应用名/界面文案（`resources.arsc`，v1.3）**——这是「改 APK 里的小文件」最常见的一类：

```jsonc
{"action":"decode","params":{"sub":"apk-arsc","path":"app.apk"}}                      // 看有哪些资源
{"action":"decode","params":{"sub":"apk-arsc-find","path":"app.apk","query":"app_name"}}
{"action":"decode","params":{"sub":"apk-arsc-patch","path":"app.apk","out":"mod.apk",
                             "key":"string/app_name","value":"我的应用"}}
{"action":"decode","params":{"sub":"apk-sign","path":"mod.apk","out":"signed.apk"}}
```

实测（真实 88MB APK）：`string/app_name = "Folia"` → `"Folia Pro Max"` → 塞回 APK →
`apk-sign` → `apk-verify ok=true` → 读回新值；**其余 11 个条目逐条比对未变**。
`apk-arsc` 输出示例：`资源表：12 条、9 个字符串、1 个包` +
`类型分布：mipmap×5、color×2、style×2、drawable×1、string×1、xml×1`。

> **✅ v2 内容摘要已与 apksig 8.6.0 逐字节对齐（曾经的"未验证项"已查清并修复）**
>
> **曾经的症状**：v2 结构解析、RSA 验签、证书解析全部通过，但重算的内容摘要与签名块记录值不符，
> 于是所有带 v2 块的正常 APK 都被判成 `ok=false`。
>
> **根因**：v2 的分块摘要**按 section 独立切块**，而旧实现把「条目区 + 中央目录 + EOCD」
> 拼成一条流再按 1MB 切。一旦条目区长度不是 1MB 的整数倍（真实包几乎一定不是），
> 第二条 section 起块边界全部错位，块数也从 86 变成 85。
> 正确算法见 apksig `ApkSigningBlockUtils.computeOneMbChunkContentDigests`：
> 三个 section 各自独立切 1MB 块；每块 `SHA256(0xa5 ‖ uint32le(块长) ‖ 块数据)`；
> 最终 `SHA256(0x5a ‖ uint32le(总块数) ‖ 各块摘要)`；参与摘要的 EOCD 需把
> 「中央目录偏移」字段改成**签名块起始偏移**（verifier 侧同样处理，见 `verifyIntegrity`）。
>
> **仲裁证据**：用 Google 官方 `apksig`（Android Gradle Plugin 同款，即 apksigner 内核）交叉验证——
> `<sample-apk-dir>\2\apk\FoliaMobile-v0.7.26.apk`（88 MB）apksig 判 `verified=true / v2 / v3 / errors=0`；
> 修正后本工具重算摘要 `aa17a539…` 与签名块记录值**完全相同**，`apk-verify` 同步转为 `ok=true`。
> 回归用例：`tests/test_apk.py::test_real_apk_v2_digest_matches_signer_record`（带真实摘要黄金值）、
> `::test_chunked_digest_keeps_sections_separate`（并反证"拼成一条流"必然得到不同结果）。
>
> 同时修正第二个假阴性：**v1 现在同时支持 `SHA-256-Digest` 与 `SHA1-Digest`**。
> 老式 Android SignApk 产物只有 SHA1 摘要，旧实现只认 SHA-256，导致
> `<sample-apk-dir>\installer.apk`（563 MB，`CN=Android` 的 AOSP 测试密钥签名）被误报"401 个条目摘要不符"；
> apksig 对同一文件判 `verified=true / v1 / errors=0`。修正后本工具 `ok=true`，与官方一致。
> PKCS#7 验签也改为按 SHA-256 → SHA-1 → SHA-512 → SHA-384 依次尝试
> （老包是 `SHA1withRSA`），并在结果里回报实际命中的 `digest_algorithm`。
>
> `apk-verify` 现在还多返回 `signing_block: {present, size, block_ids, schemes}`，
> 报告包内**存在**哪些 scheme（v2 / v3 / v3.1 / verity-padding / source-stamp）——
> 重签会丢弃 v3 块，改包前值得先看一眼。
>
> **仍然成立的操作边界**：本工具只**签** v1+v2，不签 v3/v4；`schemes` 里的 `v3` 只表示"包里原本有"，
> 重签后就没有了。自签名证书不等于受信任 CA。没有在真机上安装验证过任何重签产物。

**定位 dex 里的类与方法（v1.4）**——改 smali/dex 前先回答「那个类在哪、方法签名是什么、代码在哪」：

```jsonc
{"action":"decode","params":{"sub":"apk-dex","path":"app.apk"}}
{"action":"decode","params":{"sub":"apk-dex-find","path":"app.apk","query":"MainActivity"}}
{"action":"decode","params":{"sub":"apk-dex-methods","path":"app.apk","class":"MainActivity"}}
```

实测 `classes.dex`（34,804 字节，v037）：`37 个类、375 个 method_id、597 个字符串`；
`apk-dex-methods class=MainActivity` → `30 个方法、16 个字段`，每个方法带
`onCreate(android.os.Bundle)void code=0x4678 insns=65` 这样的签名与**代码偏移**。

> **DEX 索引的易错点（已踩）**：`encoded_field`/`encoded_method` 的 `*_idx_diff` 是「相对**同一个列表**
> 前一个元素」的差，而 static/instance 字段、direct/virtual 方法是**四个独立列表**，各自从 0 累积。
> 跨列表接着累加会得到越界下标（实测 `308+296=604 > 375`），症状是**前半段方法名正常、后半段全成
> `<string#...>`**。测试 `test_class_data_resets_index_per_list` 钉死这一条。

**APK 边界（诚实）**：不支持 ZIP64（>65535 条目 / >4GB）与加密条目；`resources.arsc` **能读能改字符串值**，
但不新增/删除资源条目、不改色值/尺寸/引用、不重建带 style 的池、不读 sparse entry（`FLAG_SPARSE`）；
`classes*.dex` **能解析结构与索引**（类/方法/字段/签名/`code_off`），但**不做反编译、不还原字节码**；
compact dex(`cdex`)/odex/vdex 不支持；只签 v1/v2，v3/v4 只识别不校验；
v2 摘要在本工具闭环内自测一致，**没有真机/Play 校验证书交叉验证**。
签名是通用打包工具能力，不做破解、不绕授权校验。
{"action":"decode","params":{"sub":"bin","path":"app.exe"}}
{"action":"decode","params":{"sub":"png","path":"x.png"}}
{"action":"decode","params":{"sub":"technique","query":"upx"}}
{"action":"decode","params":{"sub":"technique","seed":true}}
```

**`ok` 语义**（诚实优先）：

- `detect`：识别出类型即 `ok=true`；识别不出 → `ok=false`（并注明「不能据此判断它是加密的」）；
- `decode`/`auto`：**真恢复出可读文本**才 `ok=true`（判据 `score_text ≥ 60`）；
- `archive`：列出成员即 `ok=true`；**加密包 `ok=false`**（只报加密，不破解）；
- `extract`：**真写盘**才 `ok=true`；`xor`：有候选且最高分 ≥40 才 `ok=true`；`hash`：计算成功即 `ok=true`。

**`archive extract` 安全规则**（硬规则，不满足就不写盘）：只允许写到 **`data/` 目录 / 当前工作目录 /
`params.workspace`** 之下；拒绝 `../`、绝对路径、盘符、符号链接；`max_total 200MB`、`max_members 2000`、
**压缩比 >200 中止**（zip bomb）；`overwrite=false` 已存在则跳过，原因写进 `skipped`。

**`technique` 技巧库**：40 条确定性规则（信号 → 步骤）；`seed=true`（或 `index=true`）**幂等**写入 experag 的
`kind=technique`（`doc_id=tech-<id>`），之后可用 `learn sub=search kind=technique` 检索。

**边界**（比上面更重要）：

- **只识别不解包** 7z/RAR；**加密包不破解**（ZIP 靠 `flag_bits` / AES extra `0x9901` 识别，RAR/7z 只识别）；
- **PE/ELF/Mach-O 加壳判断是启发式**（节名/熵/导入数/入口位置/overlay），**只报猜测、不声称确定**；
  `packed.packer` 为空串表示**未识别**，不等于「没加壳」；
- **pyc 不反编译**（只读头）；**PNG/PDF 只做静态扫描**（不渲染、不抽图）；
- **`decode_auto` 是启发式最可能链**（束搜索深度 6、判据 `score_text ≥60`），可能漏罕见编码或选次优链；
- **不执行被分析内容**（不 import / 不 run / 不 eval）；**不绕 DRM/授权校验**。

#### 3.2.1 ELF（安卓 `.so`）6 个子命令（v1.2 新增，实现在 `dah/apk/elf.py`）
（`decode` 的子命令数：**29 → 35**；其中 APK 仍是 15 个，新增的是下面 6 个 ELF）

| sub | 必需参数 | 作用 |
|---|---|---|
| `elf` | `path` | ELF 概况：格式（elf64-le）、机器（aarch64）、类型、入口、**PT_LOAD 段表（含 `bias = p_vaddr − p_offset`）**、soname、DT_NEEDED、关键节、节/符号计数 |
| `elf-sections` | `path`，可选 `filter`/`limit` | 列节表：name/type/addr/offset/size/flags |
| `elf-symbols` | `path`，可选 `filter`/`kind`/`limit` | 列符号（`.dynsym`/`.symtab`，**优先返回已定义符号**，跨表去重） |
| `elf-va` | `path` + `addr`（`0x…` 或符号名），可选 `mode=va\|offset` | **VA ↔ 文件偏移双向换算**，给出 bias、落在哪个段（含权限）/哪个节 |
| `elf-func` | `path` + `symbol` | 函数体字节区间：文件偏移 + 长度 + 头部 hex（**不反汇编**） |
| `elf-patch` | `path` + (`symbol` 或 `addr`) + `hex`，可选 `dry_run`（**默认 true**） | 在指定位置改字节；默认只预览「原字节 → 新字节」，`dry_run:false` 才落盘 |

**为什么需要它**：手改 `libil2cpp.so` 时，脚本里往往硬编码 `off = va - 0x4000`——
段一变（换包/换版本/换架构）就全错，而且错得很隐蔽（改到了别的段）。`elf-va` 直接按 **PT_LOAD 段表**算出权威 bias：
实测该 APK 的 `libfolia_node_bridge.so` 的 R-X 段 bias 正是 `0x4000`，但这是**算出来的**，不是假定的。

**诚实边界**（照抄 `dah/apk/elf.py` 的 `describe()["limits"]`）：不反汇编、不做 C++ demangle、
不解析 `.gnu.version*` / DWARF；`elf-patch` 只允许落在**可写或可执行段**，且**不保证改完还能跑**。

### 3.3 `calc`：Decimal 精确计算

- 单条 `params.expr`；多条 `params.exprs[]` + 可选 `labels[]` → 逐行结果 + **合计**（`sum_display`，只累加成功行）；
  只传 `task="12% * 300"` 也能算（`task` 兜底当表达式）。
- 支持：`+ - * / // % **`、一元 `±`、括号、整数/小数/科学计数/下划线分隔；白名单函数
  `sqrt abs round min max sum pow log log10 exp floor ceil`；常量 `pi`、`e`；**后置百分号** `12% * 300` → `0.12*300`
  （不影响取模：`13 % 5` 仍是取模）；`prec` 可调（1~34）。
- 拒绝：名称/属性/下标/字符串/比较/布尔/推导式/赋值/lambda → `ok=false` + 明确 error；除零、Inf/NaN、语法错误同样
  `ok=false`，**不抛异常**。
- **边界**：是 **Decimal 精确值（非浮点）**，`0.1+0.2` 得 `0.3`；**不是符号计算**（`x+1` 报未知名字），也没有三角函数/复数/矩阵；
  结果量级限制 **1e-30 ~ 1e30**（超了按不正常处理），**指数上限 10,000**（防 `2**100000` 卡死），表达式长度上限 600 字符。

### 3.4 `learn`：经验沉淀 + 自有经验 RAG（FTS5 trigram）

| sub | 作用 | 关键参数 | 返回 |
|---|---|---|---|
| `capture` | 沉淀一条经验：轨迹 → 反思 → 提升 → 入索引 | `task`（这次做了什么）、`task_type`、`result=ok`、`project_key`、`fixes[]`、`notes[]` | 记录/索引条数、`trajectory_id` |
| `search` | 检索经验库 | `query`、`kind`（experience/lesson/pattern）、`limit=6` | 命中列表（kind/id/title/score） |
| `stats` | 库规模 | — | 文档数、各 kind 计数、db 路径、fts 是否可用 |
| `index` | 重建索引 | — | 索引文档数 |
| `govern` | 治理（淘汰低价值经验） | — | 经验数、淘汰条数 |
| `prune` | 只保留最新 N 条 | `keep=800`（50~5000） | 保留/删除条数 |

- 与 `recall` 的分工：**`recall` 只读**（查经验/教训、跑预防检查项）；**`learn` 负责沉淀与索引治理**。
  索引的是结构化字段（轨迹/经验/教训），**不把 DAH 自己的输出当知识**。
- **边界**：重建索引**默认只索引 `experience` + `lesson`**，`pattern`（codebank）需显式索引；
  **≤2 字中文 query** 走 `LIKE` 兜底（trigram 匹配不到）；`fts` 与 `like` 两路 **分数量纲不同**，跨路比分无意义。

### 3.5 `context`：账本四子命令 +（v0.6）上下文重建三子命令

| sub | 用途 | 关键参数 | 返回 |
|---|---|---|---|
| `add`/`search`/`pack`/`stats` | 原有事实账本 | `text`/`query`/`budget_chars` | 账本条数 / 检索命中 / 打包摘要 |
| `build` | 把「任务+约束+工作区地图+账本+经验+教训+规格+未完成项」压成一份 markdown 包 | `task`（必需）、`workspace?`、`budget_chars=1200`（200~8000） | `pack` 行数/字符数、各段大小、`dropped` |
| `resume` | 续跑包：大项目 phase/next_action/里程碑 + 最近改动 + 相关教训 | `workspace`（必需）、`budget_chars` | 同上 |
| `boost` | **廉价补上下文**：只查经验/教训/账本，**不扫盘** | `query`/`task`、`workspace?`、`limit=3`、`budget_chars≤600` | `lines`（≤limit 条） |

- 段落顺序：`task → constraints → map → ledger → experience → lessons → spec → open`；超预算按
  **open → spec → lessons → map → experience → ledger** 丢段，被丢的段名写进 `dropped`。
- **结构化压缩，不新增事实**：只摘取账本/经验/规格/状态里已有的内容；空包也是 `ok=true`（`note="no-context"`）；
  依赖模块缺失时单段记 `dropped=["map:module-missing"]`，其余照常输出。
- 什么时候用：上下文快满、换会话接手、路由说不清要干什么 → 先 `context build`（或让下面的自动机制兜底）。

### 3.6 家族层（v1.0 kit）：20 个老 action 之外还有 11 家族 / 全库 101 子命令

v1.0 把能力从「20 个 action 硬编码在本文件描述的 `toolgroup.py` 里」扩成「注册表 + 家族模块」；
v1.2 继续在**已有 action 下加子命令**（常驻 schema 不变）：

- **老 20 个 action 行为原样保留**：`help…bridge`（§3.1–§3.5 与 §5–§7 的规格、参数、边界**仍然有效**）；
  v1.2 只在其下**新增子命令**：`decode` +6 个 ELF（§3.2）、`code` +`apply`/`lint`（§3.1）、`context` +`round`（§3.5）；
- **11 个家族**（`dah/kit/`，**92 个子命令**）：`file` `text` `data` `net` `sys` `time` `media` `doc`
  `store` `report` `flow`——每个家族的 `sub` 列表、成本分级、安全标签、依赖与边界见
  [TOOLBOX.md](TOOLBOX.md) §3；模块契约见 [KIT_CONTRACT.md](KIT_CONTRACT.md)。
- **全库子命令数**：**101** = 11 家族 92 个 + 本轮新增 9 个（`decode` 的 6 个 ELF + `code` 的 `apply`/`lint` + `context` 的 `round`）。
  逐项可核：`decode` **35**（APK 15 / ELF 6 / 编码与取证 14）、`code` **13**、`context` **8**。
- **单一事实来源**：31 个 action 的 enum、`dah_help` 目录、路由关键词、`capability` 报告全部由
  `dah/kit/spec.py` 的 `Registry` 生成（本文件的 §3 表格是**文档快照**，权威以代码为准）。
- **调用方式没变**：仍是 `{"action":"file","params":{"sub":"read","path":"README.md"}}`，仍是 2 个 MCP 工具、单块结果、受 `budget_tokens` 裁剪。
- **怎么核对**：`python -m dah.kit.check`（家族数/子命令数/SPEC 校验）、`python -m dah.kit.check --caps`。

#### 3.5.1 `round`（v1.2 新增）+ 一个必须知道的坑

`context` 的子命令从 **7 个 → 8 个**（`add` `search` `pack` `stats` `build` `resume` `boost` `round`）。

- **`round`**：参数 `facts`（字符串数组，或 `{text,kind,priority}` 对象数组），可选 `round_no` / `budget_chars` / `workspace`。
  作用：把**本轮**上下文压成一块可粘贴的紧凑文本，分桶固定顺序
  **`本轮 / 改动(path:line) / 证据(命令+退出码+通过数) / 决策·未决 / 坑`**；
  超预算按 **`决策/未决` > `坑` > `证据` > `改动` > `本轮`** 的优先级裁剪，被裁的桶标 `…(裁掉 N 行)`；
  同一输入输出**逐字符一致**。典型用法：每轮结束压一次，下一轮开头用 `context(resume)` 一次性恢复。
- ⚠️ **`priority` 的语义和直觉相反**：`context(add/pack)` 的 `priority` 是 **0 最要紧、3 最不重要**（数字越小越重要）。
  写反了**不会报错**，但压缩时会**先裁掉决策和坑**——实测 20 条素材全用 `priority=3` 时，7 条关键信息一条都没留下。
- `kind` 里 `pitfall` / `bug` / `error` / `risk` / `lesson` 会归到新的 **`## 坑`** 小节；
  未知 `kind` 会按文本嗅探归类，而不是直接丢进「其它」。

```jsonc
{"action":"context","params":{"sub":"round","round_no":7,
 "facts":[{"text":"改 A.py:12 修好空指针","kind":"change","priority":1},
          {"text":"pytest 退出码 0，1766 passed","kind":"evidence","priority":1},
          {"text":"别用 priority=3 存决策","kind":"pitfall","priority":0}]}}
```

## 4. 别名与自动路由

`action` **大小写不敏感**，且先过别名表（常用词→canonical）：`search/web/rag/knowledge/query/资料/检索`→`research`；
`failure/debug/error/报错/排障`→`diagnose`；`run/build/project/项目`→`deliver`；`gate/check/test/验收/status`→`verify`；
`state/resume/impact/scale/rename`→`bigproject`；`intent/clarify/plan/规格`→`spec`；`ui/ux/color/theme/配色`→`design`；
`screenshot/截图/看图`→`vision`；`pc/desktop/本机`→`computer`；`lesson/experience/经验/教训`→`recall`；
`ledger/账本/facts`→`context`；`can/能力`→`capability`；`usage/怎么用/目录`→`help`；
`sidecar/桥接/副脑`→`bridge`；`decision/decide/risk`→`reason`。
v0.6 新增：`read/read_code/edit/patch/write_code/grep/codebase/代码/源码/改代码/写代码/解释代码`→`code`；
`math/calculate/计算/算数/求和/sum`→`calc`；`capture/distill/沉淀/吸取/存档/experience_rag`→`learn`。
v0.7 新增：`unpack/unzip/decompress/forensic`→`decode`；`解包/拆包/解码/解压/解密/脱壳/逆向/取证`→`decode`。

**结构启发式（v0.7）**：`action` 也没给、关键词也没命中时，还会看一眼 `task` 里有没有**能真解出可读文本**的
长 base64（≥16 字符）或长 hex 串——命中就直接路由到 `decode`（`_looks_encoded`，+3 / +2 分）。
防误判靠**真解一次再判**（解不出可打印内容就不算），所以 `interoperability` 这类长英文单词不会被当成 base64。

省略 `action` 时的路由规则（`classify()`，纯规则、可复现）：

- 关键词计分**中文子串 / 英文整词**：强证据 3 分、中 2 分、弱 1 分；同分按固定优先级
  `diagnose → code → decode → deliver → calc → bigproject → verify → research → design → vision → computer → learn → recall → …` 决胜；
  > **英文关键词必须整词命中（v1.2 修）**：裸子串会让 `help` 命中 `helper_value`、`test` 命中 `latest`、
  > `app` 命中 `apple`——实测「helper_value 在哪里被调用」被判给 `help` 而不是 `code`。规则：纯 ASCII 关键词
  > 按标识符边界匹配（首字符是字母/数字/下划线才要左边界，尾字符同理），中文关键词继续用子串（中文没有词边界）。
  > 路由基准 `scripts/bench_trigger.py`：**46 样本 top1 45/46 = 97.8%**（门槛 93%）。
- **安全优先**：最高分 ≤1 且与第二名同分 → 判为歧义，回 `ok=false` + 候选列表 + `action=` 写法，**不瞎猜执行**；
- 一个关键词都没命中 → `ok=false`，`下一步` 指向 `dah_help`，并**自动补 3 条相关上下文**（见 §9）；
- 不认识的 `action` → `ok=false` + 前 8 个 action + `dah_help` 指引（不抛协议错误）。

| 输入 `task` | 路由结果 |
|---|---|
| `Traceback ... KeyError ... 怎么排查` | `diagnose` |
| `帮我做一个命令行待办清单项目` | `deliver` |
| `这个界面配色太丑，给我一套深色 UI 配色` | `design` |
| `帮我看看这个截图有没有对齐问题` | `vision` |
| `以前修过类似的导入错误吗` | `recall` |
| `这个改动会影响哪些文件` | `bigproject` |
| `A 和 B 选哪个，帮我权衡` | `reason` |
| `解释一下 main.py 里的 main 函数` | `code` |
| `算一下 12% * 300 + 0.1 + 0.2` | `calc` |
| `把这次的经验沉淀到经验库` | `learn` |
| `这段乱码是什么` | `decode` |
| `帮我解包这个压缩包` | `decode` |
| `SGVsbG8sIERBSCE= 这是裸 base64 吗` | `decode`（结构启发式） |
| `这文件打不开，格式未知` | `decode` |
| `这个 exe 是什么壳` | `decode` |

## 5. 结果格式与预算裁剪

`tools/call` 的 `content` **恰好 1 块**，`isError` 恒 `false`（内部异常也降级成 `fail` 文本，不抛到协议层）：

```
DAH[capability] ok 0.3s budget=600
结论：能力边界：可交付 12 类，不可交付 6 类
关键：
· 可交付：…
证据：…
下一步：要交付某类项目直接 action=deliver（需求不清会先回澄清问题）
log：<repo-root>\data\toolgroup_logs\20261121-103039-315-capability.json
```

- 行首标记固定（测试按前缀断言）：`DAH[` / `结论：` / `关键：` / `· ` / `证据：` / `下一步：` / `log：`；
  空段自动省略，`结论`/`下一步`/`log` 必保留。
- `budget_tokens` 夹取到 **[120, 4000]**，默认 **600**；header 里的 `budget=` 回显**夹取后**的值。
- 超预算裁剪顺序：**先证据**（`…（另有 N 条证据已省略）`）→ **再关键行**（`…（另有 N 行关键信息已省略）`）
  → 最后缩结论/下一步；上限：结论 400 字、关键行 24 行×200 字、证据 8 条×220 字、下一步 300 字。
- 要完整结构就别跟预算较劲：结果里的 `log：` 是**完整版**绝对路径，按需再读那个 JSON。
  若某个 `data` 字段本身超大，日志里看到的是 `<omitted N chars; full content: <路径>>` 占位——
  **直接读那个 full 路径**（`data/toolgroup_logs/raw/` 下的 raw sidecar）即可拿到全量（2026-12-27 起）。

## 6. log 落盘与调用审计

| 项 | 说明 |
|---|---|
| 明细日志 | `data/toolgroup_logs/YYYYMMDD-HHMMSS-mmm-<action>.json`（`DAH_DATA_DIR` 可改数据根） |
| 保留策略 | 只保留最新 **200** 个；单文件上限 200,000 字符（超了 `data` 字段替换为占位） |
| 超大字段 | 单个 `data` 字段 json >8,000 字符时，全量落 `data/toolgroup_logs/raw/`，日志占位带 `full content: <路径>`；整条日志超上限时另落 `raw/<stamp>-<action>.full.json` 并给 `full record: <路径>` |
| raw 轮转 | `raw/` 保留最新 `LOG_KEEP*2=400` 个，随日志一起清理 |
| 单次审计 | `data/toolgroup_logs/calls.jsonl` 追加一行：`ts/action/ok/latency_ms/est_tokens/budget_tokens` |
| 失败降级 | 落盘失败不影响返回，`log：` 显示 `（未落盘）` |
| 日志内容 | `ts/tool/action/ok/latency_ms/budget_tokens/conclusion/key/evidence/next/data` |

> `LOG_DIR` 是模块级 `Path`，测试可直接 monkeypatch，不污染真实 `data/`。

## 7. 安装与回滚

```powershell
cd <repo-root>
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --install              # 安装（默认 --mode group）
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --install --mode full  # 回滚为 23 工具完整模式
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --check                # 查状态（默认动作）
<slm2-root>\.venv\Scripts\python.exe scripts\install_mcp.py --remove               # 卸载（字节级还原）
```

- 其他开关：`--dry-run`（只预览）、`--json`（自动化输出）、`--home`/`--profile`（指向任意 DSH 目录）、
  `--python`/`--cwd`（覆盖解释器/工作目录）；`--install`/`--remove`/`--check` 三选一，缺省即 `--check`。
- 写入位置：`~/.dsh/profiles/<profile>/cordis.patch.yml` 的 `- insert:` 块内、`mcp-slm-tools` 之前，
  标记段 `# >>> dah-mcp` … `# <<< dah-mcp`；entry id 恒 `mcp-dah`、serverName 恒 `dah`，
  只换 `-m` 后面的模块（`dah.toolgroup` 或 `dah.mcp_server`），改前备份 `cordis.patch.yml.bak-dah-<ts>`。
- `--check` 输出：是否已安装、**模式**（模块 + 期望模式）、结构完整、**模式一致（`mode_ok`）**、
  python（有效）、dah 包可导入、cwd（有效）、`problems` 列表；**退出码 0 = 就绪**，1 = 未就绪。
- **改完要重启 DSH**（关闭再打开桌面应用，或重启 dsh web 进程）才看到新工具表。
- 不经 DSH 也能自检：`python -m dah.toolgroup --version` / `--list-tools` / `--selftest`。

## 8. 真实证据（实测，2026-11-21）

**schema 成本**（`data/bench/token_audit_v2.json` 的 `budget_check`；我另按 `json.dumps(tool_specs(), ensure_ascii=False)`
+ `est_tokens` 复测一致）：

| 形态 | 工具数 | action | chars | est tokens |
|---|---|---|---|---|
| full `dah.mcp_server` | 23 | — | 12,590 | 4,510 |
| group（v0.5） | 2 | 16 | 1,045 | 399（-91.2%） |
| group（v0.6） | 2 | 19 | 1,009 | 363（-92.0%） |
| **group（v1.0）** | 2 | **31** | **1,136** | **399（-91.2%）** |

断言口径 ≤1,400 chars 且 ≤400 est tokens：实测 **1,136 / 399**，两项都过（token 余量 1）（enum 31/31 与 `ACTIONS` 一致）。
**紧凑 wire 口径**：group **1,052 chars / 375 tokens**，full 11,804 / 4,292 —— 省 **3,917 tokens（91.3%）**。

**e2e 一键交付**（`action=deliver`，实测）：**16.9 s**、计划 **41 任务 / 4 层**、**4 个 milestone 门禁全过**、
返回 envelope **195 est tokens**；工作区 `data/bench/toolgroup_e2e/todo_cli`，独立复验
**43 个 pytest 通过**、`python main.py --help` 正常。

**测试**（v0.7.0 基线）：`tests/test_forensic.py` **50 passed（5.86 s）**、`tests/test_decode_toolgroup.py` **80 passed（7.48 s）**、
`tests/test_experag.py` **32 passed（1.60 s）**——三套件合计 **162**，零写入真实 `data/`（前后快照一致）。
全量 `pytest tests` 数字由 README 维护，本文不重复。

**① 单次调用（20 action 全部实测**，`data/bench/toolgroup_v2.json`，快照 sha16=`6896ed78`，offline 禁网禁 sidecar）：
median **116.5** / p95 **245** / max **259** / min **76** / 合计 **2,661** est tokens；**超预算 0 条**；
**20/20 调用成功**、**20/20 单块文本**、**20/20 无 `structuredContent`**、格式合规 20/20。
（`deliver` 故意缺 `task`；`research`/`vision`/`computer` 无 sidecar → 三者**诚实降级** `ok=false`，`degraded_honest` 全通过。）

| action | tokens | action | tokens | action | tokens |
|---|---|---|---|---|---|
| `capability` | 259 | `computer` | 129 | `verify` | 95 |
| `think` | 245 | `deliver` | 110 | `context` | 93 |
| `help` | 180 | `vision` | 105 | `reason` | 92 |
| `research` | 174 | **`code`** | **123** | `bigproject` | 90 |
| `spec` | 172 | **`calc`** | **97** | **`learn`** | **81** |
| `design` | 154 | **`decode`** | **153** | `bridge` | 80 |
| `diagnose` | 153 | | | `recall` | 76 |

**② 投影（工具表 + N 次调用输出，group vs full）**

| 调用次数 | group | full | 省 |
|---|---|---|---|
| 1 次 | **520** | 5,425 | 4,905（**90.4%**） |
| 10 次 | **1,718** | 13,659 | 11,941（**87.4%**） |
| 50 次 | **7,042** | 50,255 | 43,213（**86.0%**） |

每次输出均值：group **133.1**（20 action）/ full **914.9**（11 个可映射 action）。
11 个有等价工具的 action 直接对账：**10,064 → 1,509 tokens（-85.0%）**，中位 **717 → 95**。

**③ 路由与延迟**：top-1 **31/31**（新增 5 条 decode 说法：乱码/解包/裸 base64/格式未知/什么壳）；歧义 0、无法路由 0；
独立触发基准 **46/46**（`scripts/bench_trigger.py`，阈值 0.93，exit 0）。
**热态延迟**（3 轮 × 每 action 3 次，单机单进程）：p50 **3.2 ms** / p95 **6.4 ms** / max **7.4 ms**。
逐条 p50（ms）：`help` 2.2 / `deliver` 2.0 / `verify` 7.4 / `diagnose` 2.7 / `reason` 2.5 / `think` 2.6 /
`research` 2.5 / `spec` 2.6 / `design` 6.4 / `vision` 2.7 / `computer` 5.3 / `recall` 5.0 / `context` 5.1 /
`bigproject` 4.8 / `code` 3.9 / `calc` 3.0 / **`decode` 3.4** / `learn` 4.1 / `capability` 3.2 / `bridge` 3.1。
**冷态首调**（ms）：`learn` **2,551.8**（建 FTS 索引）、`recall` 511.3、`verify` 108.6、`diagnose` 24.8、`research` 16.4、
`bigproject` 14.4、`design` 14.0、`spec` 10.8、**`decode` 5.4**、`capability` 4.4、`context` 3.8、`code` 3.7、`help` 2.8、
`calc` 2.1、`reason` 1.9、`computer` 1.7、`vision` 1.6、`bridge` 1.6、`think` 1.4、`deliver` 1.2。
**微基准（×5 中位）**：`code(map)` 2.8 ms / 123 tok、`code(explain)` 3.4 ms / 162 tok、`calc` 2.5 ms / 97 tok、
`learn(search)` 3.1 ms / 107 tok、**`context(boost)` 7.6 ms** / 145 tok（19 个老 action 里最慢热路径）。

**④ 确定性**：action ok 判定 2 轮一致、路由决胜一致、**归一化正文逐字一致**
（原始文本会因 header 含延迟/token 数而不同，这是设计）。

**⑤ decode 专项基准**（`scripts/bench_forensic.py`，63 个合成样本，exit 0）：
accuracy **63/63 = 1.0000**、崩溃 **0**；tokens 中位 **11** / p95 **28** / max **54**（合计 921）；
延迟 p50 **0.0 ms** / p95 **2.6 ms** / max **6.133 ms**。

**成本对比（11 个有等价工具的 action，`token_audit_v2.json`）**：full 合计 **10,064 → group 1,509 tokens（-85.0%）**，
中位 **717 → 95**。无 sidecar 时 `research`/`vision`/`computer` **3/3 如实降级**（`ok=false` + degraded）。

**历史对照（别和上面混比）**：v0.6 = 19 action / schema 1,009 chars·363 tok / 单次中位 110 / p50 3.2 ms 左右；
v0.5 = 16 action / 1,045·399 / 单次中位 136 / 33 任务 33/33。三轮的 per-call 口径不同（v0.5 是 33 任务跑一轮，
v0.6 是 19 action × 3 次重复，v0.7 是 20 action × 3 轮），**只看趋势**。

**环境**：dah 0.7.0、Python 3.12.3、离线模式（禁网 + 禁 sidecar）、隔离 data 目录 `data/bench/v2_data`、
`DAH_AUTOCAPTURE=0`；真实经验库测量前后指纹一致（未被改动）。

**原始数据**：`data/bench/token_audit_v2.json`（schema/投影/11 action 成本）、`data/bench/toolgroup_v2.json`
（20 action/路由/延迟/确定性）、`data/bench/forensic.json`（decode 专项）、`data/bench/trigger.json`（触发专项）；
逐次明细日志在 `data/toolgroup_logs/`。

## 9. 自动机制（隐形兜底，v0.6 两条 + v0.7 三条）

| 机制 | 何时触发 | 做什么 | 结果里怎么看 |
|---|---|---|---|
| `_boost_lines` **自动补上下文** | 只传 `task` 且**路由失败**（0 命中）或**判为歧义**（弱证据打平） | 调 `ctxbuild.boost(task, limit=3, budget_chars=500)`，只查经验/教训/账本（**不扫盘**） | `关键：` 段多出最多 3 条 `相关上下文：…`；`下一步` 末尾追加「已按经验/账本自动补了上下文」 |
| `_attach_capture` **自动沉淀经验** | `deliver` / `verify` **每次执行完**（成功记 `result=ok`，失败记 `result=failed`） | 调 `experag.capture(task≤400 字, task_type, result, project_key=工作区名)` → 轨迹→反思→提升→入 FTS 索引 | `关键：` 段多一条 `经验已沉淀：N 条（learn sub=search 可查）`；异常时显示「经验沉淀跳过（异常类型）」 |
| **`_cross_hint` 交叉提示**（v0.7） | 模型**显式**传了别的 action，但文本强信号（≥3 分）指向 `decode`/`calc`/`code`/`diagnose` | 用 `classify()` 复核；命中就追加一行提示 | `关键：` **最前面**多一行 `提示：这段文本更像 decode（信号分 N），可先 action=decode 再回来`。**只提示、不改变行为**（不偷偷换 action，结果仍是你指定的那个） |
| **decode 自动沉淀**（v0.7） | `decode` 的 `auto`/`decode`/`archive extract` **真解出内容或真写盘**时 | 调 `experag.capture(task_type="decode", result="ok", notes=[解码链/类型])` | `关键：` 段多一条 `经验已沉淀：N 条（learn sub=search kind=experience 可查）`；失败或无内容时**不写** |
| **技巧库落库**（v0.7） | `learn sub=index` 或 `decode sub=technique seed=true` | 把 `forensic.TECHNIQUES` **40 条**以 `kind=technique`（`doc_id=tech-<id>`）**幂等**写入 experag | `结论` 显示「技巧库入库：写入 N 条，跳过 M 条」；之后 `learn sub=search kind=technique` 可检索 |

- 五个机制都**只增不减、失败静默**：任何异常只让那条提示消失或降级成一行说明，**不会**因此把 `ok=true` 翻成 `false`。
- `_cross_hint` 的提示行**放在最前面**，不会被预算裁剪掉（预算是从尾部砍关键行的）。
- 自动沉淀的**跳过条件**（避免污染真实经验库）：`DAH_AUTOCAPTURE=0` 显式关闭；工作区路径含 `pytest-` / `/temp/` /
  `/tmp/`（测试临时目录）时跳过；没有 workspace 也跳过。
- 路由成功时**不**补上下文——`boost` 是兜底，不是每次都跑；想要完整包就显式 `context sub=build`。

## 10. 能力边界（诚实）

- **合成蓝图 = 通用 CRUD 模板语义**：`deliver` 在没有「## 蓝图」JSON 时会用确定性合成蓝图
  （`crud-cli` / `data-report`），子命令是通用语义（`add`/`list`/`search`/`sum` 这一档），**不是需求逐字定制**；
  要逐字定制就在 SPEC 里给出「## 蓝图」JSON，或用 `params.kind` / `params.modules` 调规模。
- **schema 余量只有 13 tokens**（387/400，chars 1,057/1,400）：再加 action 或加长描述前先看余量，测试会挡住超预算。
- **节省比例是 est_tokens 字符估算**（`cjk*1 + 非cjk/3.6`），不是真实分词器；**同口径对比有效，绝对值有偏差**。
  成本对比只覆盖 **11 个有等价工具的 action**：`code`/`calc`/`learn` 在 full 里没有等价工具，
  `deliver` 会真跑构建、`research`/`vision`/`computer` 依赖 sidecar，**都未计入**——所以"每次省 85%"是指这个子集。
- **`research` 中文检索依赖本机 SearXNG**，结果可能有噪声；证据不足时会明说缺口，不会硬凑。
- **sidecar 不可用就 `ok=false`**（slm/guard/pc 任一缺失），绝不伪造成功；先 `action=bridge` 看状态。
- **`bridge` 的证据文案会变**：同会话内随 pc sidecar 探测状态变化（非随机，但不保证逐字稳定）。
- **DAH 不是 LLM**：没有参数化知识、不做生成式发挥；`think` 是真实决策字段的逐条转写，
  `deliver` 只组合已验证模式，其它项目走 scaffold 并如实报告。
- 需求模糊时 `deliver` **先回澄清问题**（`ok=false`，最多 3 条），不会闷头生成；想直接开跑加 `params.assume=true`。

v0.6 新能力域的边界（同样不美化）：

- **`code explain` 是 AST 结构解读**（签名/文档/参数/复杂度/调用），**不是语义理解**；`called_by`/`tests` 靠名字匹配，属
  **best-effort**，命中不到不代表没有调用/测试。
- **`code` 的写改有保护但不等于安全**：带 `.dah_backups` 备份 + 语法校验，失败不落盘/回滚；**非 UTF-8 源文件会 `ok=false`**；
  **>2MB 文件 `lines=None`**；`search` 对 **>400KB 文件只搜头部**（可能漏命中）；只读 400 行/次、检索 200 条上限。
- **`calc` 是 Decimal 精确值，不是符号计算**：范围 **1e-30 ~ 1e30**、指数上限 **10,000**、表达式上限 600 字符；
  `x+1` 这类符号式会报未知名字；没有三角函数/复数/矩阵。
- **`learn` 的经验 RAG 不是通用知识库**：重建索引**默认只收 `experience` + `lesson`**（`pattern` 需显式索引）；
  **≤2 字中文 query 走 `LIKE` 兜底**；`fts` 与 `like` 的**分数量纲不同**，跨路比分无意义；沉淀的是 DAH 自己的结构化记录，
  不当"外部知识"。
- **`context build` 是结构化压缩，不新增事实**：只摘账本/经验/规格/状态里已有的内容；超预算按
  open→spec→lessons→map→experience→ledger 丢段并报 `dropped`；`boost` **不扫盘**（看不到工作区文件结构）。
- **自动沉淀是全量记录**：`deliver`/`verify` 每次跑完都会沉淀一条（成功 `ok`、失败 `failed`），所以经验库里会有失败样本；
  觉得噪声大就 `learn sub=govern|prune` 治理，或用 `DAH_AUTOCAPTURE=0` 关掉。

v0.7 `decode` 的行为与边界（同样不美化）：

- **`decode` 支持只传 `task`**：模型把密文直接放 `task` 时也会解；但如果 `task` 是**纯人话且解不出链**，
  会明确回 `ok=false` + 提示改传 `params.text`（**不假装成功**）。
- **`strings` 带 `query` 时采用分片提取**（每片 128KB、每片独立配额），避免 `forensic` 的 2,000 条截断
  导致大文件里靠后的串搜不到；代价是**跨片边界的超长串可能被切断**（实测：268KB 的 `python.exe` 过滤 `python`，
  从 0 条 → 20 条）。
- **只识别、不解包/不破解**：7z/RAR 只认格式不展开；加密 ZIP 只识别（`flag_bits` / AES extra `0x9901`）不尝试密码；
  **PE/ELF/Mach-O 加壳是启发式猜测**（`packed.packer` 空串 = 未识别，≠ 没加壳）；
  **pyc 不反编译**；**PNG/PDF 只静态扫描**；**不执行被分析内容**（不 import/run/eval）；**不绕 DRM/授权**。
- **判断类输出只当线索**：文件类型/加壳猜测/哈希候选/编码链都是「最可能」，要定论得再用 `hash` 比对或人工确认。

## 11. 排障

| 现象 | 处理 |
|---|---|
| DSH 看不到 `mcp__dah__*` | `install_mcp.py --check` 看 `mode_ok`/`python_ok`/`package_ok`；确认 `cwd=<repo-root>`；重启 DSH |
| 工具表还是 23 个 | 仍是 `--mode full`：重跑 `--install --mode group` 后重启 |
| 结果是 `fail` 且提 `dah_help` | `action` 写错或 `task` 没关键词；先 `dah_help` 再显式传 `action=` |
| `verify`/`bigproject` 回缺参 | 按 `下一步` 补 `params.workspace`；示例见 §3 |
| 输出被截断 | 抬头看 `budget=`；调大 `budget_tokens`，或直接读 `log：` 指向的完整 JSON |
| `deliver` 很慢 | 属长任务（生成 + 门禁 + pytest 子进程）；DSH 侧 `toolCallTimeoutMs=600000`（10 分钟） |
| `code` 报「需要 params.workspace」 | 传工作区；或给**绝对** `path`（会取它所在目录当根）；路径必须在工作区内 |
| `code(write/patch)` 回 `ok=false` | 看 `下一步`：语法校验失败会**回滚**；多处锚点命中换更精确的 `anchor` 或指定 `occurrence` |
| `calc` 报未知名字 | 是 Decimal 计算器不是符号运算：只能用 `pi`/`e` 与白名单函数；检查括号与除零 |
| `learn(search)` 没命中 | 先 `learn sub=stats` 看库规模；空库用 `sub=index` 重建；≤2 字中文走 LIKE 兜底、可换更长关键词 |
| `context(build)` 段太少 | 看 `dropped` 与 `budget_chars`（默认 1,200，可到 8,000）；`boost` 本来就不扫盘 |
| 家族 action 报「没有这个能力家族 / 没有子命令」 | 用 `python -m dah.kit.check` 看家族是否落地；`dah_help query=<家族>` 看该家族 sub 列表；未知 sub 会附近似候选 |
| 家族写操作被拒（`file write/delete`、`media chart` 落盘…） | 写只能落在 **CWD / `DATA_DIR` / `params.workspace`**；删除必须 `confirm=true` 且进回收站（`safety.roots()` 可查允许根） |
| `decode` 说「没找到可解码内容」 | 那是**纯人话**兜底：把密文放进 `params.text`（或 `hex`），文件用 `path`；别把"这段乱码是什么"整句当密文 |
| `decode(auto)` 解出的不是我想要的 | 看 `关键：` 的 `解码链`/`逐层可读性`；指定算法用 `sub=decode` + `codec`/`chain`，或 `sub=xor`/`sub=strings` 换方向 |
| `decode(strings)` 搜不到关键词 | 大文件已按 128KB **分片**扫（跨片超长串可能被切断）；可加 `min_len`、`regex=true`，或先 `sub=detect` 确认是文本还是压缩 |
| `decode(archive)` 说「加密」 | 只识别不破解：用你自己的密码在合法工具里解；确要取证就 `sub=strings` 看是否泄露线索 |
| `decode(bin)` 说「未识别加壳」 | 那是**没命中特征**，不等于没加壳：再 `sub=entropy` 看高熵块、`sub=strings query=UPX` 交叉验证 |

## 12. 风险与未验证（读前必看）

| 风险 / 未验证 | 依据 | 影响与对策 |
|---|---|---|
| **`research` 有 90 s 进程内冷却** | 失败后同进程重试不会立即恢复；bench 因此把它排除在正文一致性比对之外 | 连续失败别猛重试，等冷却或换关键词；这也是"证据文案会变"的例外来源 |
| **`learn` 冷启动 ~2.5 s** | v0.7 实测冷态首调 `learn` **2,551.8 ms**（建 FTS 索引；v0.6 三次为 1,474/2,500/2,472 ms） | DSH 侧短超时可能判超时：首次使用先 warmup（如先 `learn sub=stats` 触发建库） |
| **`context(boost)` 6.8–9.3 ms 是最慢热路径** | v0.7 微基准 ×5 中位 **7.6 ms**；v0.6 三次 9.3 / 7.2 / 6.8 ms | 它只在路由失败/歧义兜底时自动跑，正常调用不受影响 |
| **`decode_auto` 是启发式最可能链** | 束搜索深度 **6**、成功判据 `score_text ≥60`、短串已归一化 | 可能**漏罕见编码**或选**次优链**；解不出就依次试 `sub=decode codec=…` / `sub=xor` / `sub=strings` |
| **PE/ELF 加壳判断是启发式** | 节名/熵/导入数/入口位置/overlay 打分；`packed.packer` 空串=未识别 | **未见特征 ≠ 没加壳**；结论只能当线索，别写"确定加壳/确定无壳" |
| **`archive` 嵌套包按文件名校验，不读内容魔数** | 嵌套项只做名字/扩展名推断 | 改名过的嵌套包会被判错类型；要确证就对单个成员再 `sub=detect` |
| **加密 ZIP 只识别不解密，RAR/7z 只识别** | ZIP 靠 `flag_bits` / AES extra `0x9901`；RAR/7z 无解包实现 | 只报「加密」并给合法下一步；不爆破、不绕授权 |
| **decode 真实样本覆盖有限** | bench 63 例全是**合成样本**（不是真实恶意样本） | accuracy 1.0000 只代表合成分布；真实样本请当"线索生成器"，别当鉴定结论 |
| **`est_tokens` 是字符估算** | `cjk*1 + 非cjk/3.6`，非真实分词器 | 只用于同口径对比；绝对值与具体 tokenizer 有偏差 |
| **bench fixture 是最小合成工作区 + 空隔离库** | 所以 `recall`/`learn`/`context` 输出偏小 | 真实项目库里这三类输出会更大 → 本页 tokens 是**保守值** |
| **未跑 `--real-sidecars`** | 本轮 offline（禁网禁 sidecar） | `research`/`vision`/`computer` 的真实联网/模型行为**未测**，只验证了降级路径 |
| **数字只对快照 `6896ed78` 有效** | `dah/toolgroup.py` **137,072 B**（`dah/forensic.py` 124,170 B / `6d1450a5`）；相对 v0.6 快照改了三处**真 bug**（decode 只传 task 不认密文、`strings` 带过滤词漏匹配、cross-hint 被预算裁掉），**数值已重跑** | 改代码后必须重跑 `python scripts/bench_toolgroup_v2.py --json`（decode 专项跑 `scripts/bench_forensic.py`），不要沿用本页数字 |
| **v1.0 起含 11 个 kit 家族，边界随之扩展**（本页 §3.6） | kit 基准：`data/bench/kit.json`（11 家族 92 子命令、ok_rate 1.0、崩溃 0、tokens 中位 78.5、延迟 p50 3.51 / p95 26.54 ms） | 家族层边界（YAML 子集、PIL 残包降级、PDF 扫描件不可提取、7z/RAR 只识别、写操作仅允许根内）见 [TOOLBOX.md](TOOLBOX.md) §7，**不要拿老 20 action 的边界去推断家族能力** |
| **家族层的「预期失败」不是缺陷** | kit 基准 3 条预期失败：`media.exif`/`media.resize`/`media.crop`（本机 PIL 残包；其余 6 条已挪回分母并通过） | 缺依赖/无交互环境/无网络时的**诚实降级**；报 `ok=false` + 下一步是设计行为，别当 bug 修（要真跑得装 Pillow 或给可用环境） |
| **E: 盘写库曾慢 ~290 ms（最差 430 ms）** | 同机对照：rollback journal ~290 ms；WAL + 每次开关连接 300~430 ms（关闭触发 checkpoint）；**WAL + 线程内复用连接 0.0~0.2 ms**（首次 46 ms 建连接），`store` p50 2.81 ms | 不要把 `store` 的慢归因到 DAH 逻辑；库里若见 `journal_mode` 非 WAL 先查存储层 |

> 只要改的是描述文案（不动 action/参数/返回结构），schema 的 chars/tokens 会变但 `budget_tokens` 语义不变；
> 改了 action 或参数，就要重跑 schema 断言（≤1,400 chars / ≤400 tokens）与 bench。
