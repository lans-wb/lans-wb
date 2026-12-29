# DAH 全表：31 个 action / 全部子命令与参数面

> **本文件由 `data/gen_dispatch_doc.py` 从注册表生成，不要手改**（改完跑一次生成器；
> `tests/test_dispatch_doc.py` 会拦住过期文档）。
>
> 它**不进上下文**：常驻提示只留「信号 → action」一行一条（`~/.dsh/AGENTS.md` §10），
> 细节按需查 —— 模型用 `dah_help query=<词>`（一次 60~200 tokens），人看这份表。
>
> 口径：参数面里带 `?` 的是可选，不带是必需（`tests/test_legacy_subs.py` 对着代码里的
> 必需参数表核对，写错就红）。


## 交付/验收

### `deliver`（0 个子命令）

- 参数：`task, workspace?, spec_path?, assume?, cleanroom?`
- 何时用：一句话交付项目：规格→计划→生成→门禁→报告
- 示例：`{"action":"deliver","task":"做一个命令行待办工具","params":{"assume":true}}`

### `verify`（0 个子命令）

- 参数：`workspace, milestone?, cleanroom?`
- 何时用：跑项目门禁/看状态（真实验收，不是口头完成）
- 示例：`{"action":"verify","params":{"workspace":"data/trash/mod3"}}`

### `spec`（4 个子命令）

- 参数：`sub(intent|clarify|spec|plan), text?, spec_path?`
- 何时用：需求澄清/规格确认书/任务 DAG
- 要点：输出可直接喂给 deliver/bigproject
- 示例：`{"action":"spec","params":{"sub":"spec","text":"做一个命令行待办工具，JSON 存储，支持增删改查"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `intent` | `context?,answers?,out?,spec_path?,text?` | 需求澄清（歧义点/缺失项） |
| `clarify` | `limit?,context?,answers?,out?,spec_path?,text?` | 把追问收敛成确认书 |
| `spec` | `context?,answers?,out?,spec_path?,text?` | 生成规格确认书（需求不够明确会拒绝冻结） |
| `plan` | `spec_path,context?,workspace?,answers?,out?,text?` | 把规格拆成任务 DAG |

### `bigproject`（5 个子命令）

- 参数：`sub(state|resume|impact|scale|rename), workspace?, changed?, old?, new?, apply?`
- 何时用：大项目状态/断点续跑/改动影响面/规模规划/符号改名（默认只预览）
- 要点：默认只预览；rename 要 apply=true 才写盘
- 示例：`{"action":"bigproject","params":{"sub":"impact","workspace":"...","changed":["src/app.py"]}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `state` | `workspace` | 项目状态快照（进度/里程碑/缺口） |
| `resume` | `workspace` | 断点续跑（读状态给出下一步） |
| `impact` | `changed?,workspace` | 改动影响面（哪些文件/测试受影响） |
| `scale` | `kind?,modules?,spec_path?,workspace?` | 规模规划（拆层/拆任务） |
| `rename` | `apply?,new,old,workspace?` | 符号改名（默认只预览，apply=true 才落盘） |


## 排障/推理

### `diagnose`（0 个子命令）

- 参数：`task|text, workspace?`
- 何时用：报错/日志失败归因（假设排序+最小诊断集+下一个探针）
- 示例：`{"action":"diagnose","task":"<traceback 文本>"}`

### `reason`（0 个子命令）

- 参数：`mode?, text, options?, criteria?, weights?`
- 何时用：多准则决策/规格评审/风险登记（确定性规则引擎）
- 示例：`{"action":"reason","params":{"mode":"decision","options":["A","B"],"criteria":["成本","风险"]}}`

### `think`（0 个子命令）

- 参数：`task|text, mode?, workspace?`
- 何时用：把推理步骤逐条展开（大声思考，非 LLM 生发）
- 示例：`{"action":"think","task":"<报错>"}`


## 资料/设计

### `research`（0 个子命令）

- 参数：`task|question, queries?, local_only?`
- 何时用：事实/资料/最新信息（本地 RAG+联网，带引用与证据缺口）
- 示例：`{"action":"research","task":"Python 的 GIL 是什么"}`

### `design`（0 个子命令）

- 参数：`query|task, platform?`
- 何时用：设计系统：配色/字体/版式/UX 规则
- 示例：`{"action":"design","task":"SaaS 数据看板 深色"}`


## 代码/计算/解包

### `code`（13 个子命令）

- 参数：`sub(map|read|explain|search|symbols|write|patch|test|trace|refs|run|apply|lint), workspace, path?, paths?, symbol?, query?, text?, diff?, dry_run?, context?, word?, lang?`
- 何时用：代码读写/结构解释/检索/符号索引/跑测试（含失败定位与 traceback 溯源）
- 要点：test 用 paths 传文件列表（默认 300s；超时会明说「没跑完」，不算通过）；改代码先 search/symbols 定位再 patch/apply
- 示例：`{"action":"code","params":{"sub":"explain","workspace":".","path":"dah/toolgroup.py","symbol":"dispatch"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `map` | `limit?,max_depth?,path?,paths?,workspace?` | 工作区结构地图（文件/行数/入口） |
| `read` | `end?,limit?,start?,path?,paths?,workspace?` | 读文件片段（可给 start/end 行范围） |
| `explain` | `end?,limit?,start?,path?,paths?,workspace?` | 解释文件或符号（签名/文档/参数/复杂度） |
| `search` | `context?,count_only?,glob?,lang?,limit?,query?,regex?,word?,path?,paths?,workspace?` | 全文或正则检索（带上下文、按相关性排序） |
| `symbols` | `lang?,limit?,query?,path?,paths?,workspace?` | 多语言符号索引（定义文件名与行号） |
| `write` | `content?,overwrite?,text?,verify?,path?,paths?,workspace?,limit?` | 整文件写入（备份+语法校验+失败回滚） |
| `patch` | `anchor?,occurrence?,replacement?,verify?,path?,paths?,workspace?,limit?` | 按锚点局部替换（不整文件重写） |
| `test` | `extra_args?,path?,paths?,target?,tb?,workspace?,limit?` | 跑 pytest（paths 传文件列表，计数读 junit） |
| `trace` | `context?,text?,traceback?,path?,paths?,workspace?,limit?` | traceback 定位出错帧与源码行 |
| `refs` | `limit?,symbol?,path?,paths?,workspace?` | 找定义/调用/测试引用 |
| `run` | `path,paths?,workspace?,limit?` | 执行脚本（exit code + 关键输出） |
| `apply` | `allow_offset?,create_new?,diff?,dry_run?,path?,paths?,workspace?,limit?` | 应用 unified diff（先 dry_run 预览） |
| `lint` | `max_items?,path?,paths?,workspace?,limit?` | 静态检查（ruff/flake8 或内置 AST） |

### `calc`（0 个子命令）

- 参数：`expr|exprs, labels?, prec?`
- 何时用：精确计算（Decimal；0.1+0.2=0.3，支持百分号与 sqrt/round 等）
- 示例：`{"action":"calc","params":{"expr":"12% * 300 + 0.1 + 0.2"}}`

### `decode`（44 个子命令）

- 参数：`sub(auto|detect|decode|strings|entropy|xor|hash|archive|bin|pyc|png|pdf|jwt|technique|apk*|elf*), path?, text?, hex?, chain?, name?, out?, changes?, addr?, symbol?, filter?, kind?`
- 何时用：解包/解码/编码识别/加壳与二进制取证；APK 清单·条目·替换·重打包·签名·校验；安卓 .so（ELF）段表·符号·VA↔文件偏移换算·函数字节·重定位表(reloc)·dry-run 改字节
- 要点：APK 改包四步 apk-replace→apk-repack→apk-sign→apk-verify；ELF 地址换算走 elf-va（别硬编码 va-0x4000）；不破解密码/不绕 DRM
- 示例：`{"action":"decode","params":{"sub":"auto","text":"SGVsbG8sIERBSCE="}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `auto` | `path?,text?,hex?` | 自动识别编码并解一步（起手用） |
| `detect` | `path?,text?,hex?` | 判类型/编码，不解码 |
| `decode` | `path?,text?,hex?,chain?` | 按指定编码解码（base64/hex/url…） |
| `strings` | `path?,filter?` | 提可读字符串（可过滤） |
| `entropy` | `path?` | 熵与加壳判断 |
| `xor` | `path?,text?,hex?` | 单字节 XOR 爆破找明文 |
| `hash` | `path?,text?` | 识别哈希类型或算摘要 |
| `archive` | `path?,name?` | 列/解压缩包（zip/gz/tar…） |
| `bin` | `path?` | 二进制结构预览（魔数/头/段） |
| `pyc` | `path?` | pyc/marshal 结构与反编译线索 |
| `png` | `path?` | PNG 块结构与隐藏数据 |
| `pdf` | `path?` | PDF 结构（不 OCR） |
| `jwt` | `text?` | JWT 解码（不验签） |
| `technique` | `path?,text?` | 编码链技巧：该先试什么 |
| `apk` | `path` | 解清单（包名/版本/权限/组件） |
| `apk-list` | `path,filter?` | 列条目（按大小/类型） |
| `apk-read` | `path,name` | 读某个条目（axml 转可读） |
| `apk-extract` | `path,out` | 解包到目录 |
| `apk-replace` | `path,changes,out` | 替换条目内容（改包） |
| `apk-repack` | `path,out` | 重打包 zip（不签名） |
| `apk-sign` | `path,out` | v1+v2 重签 |
| `apk-verify` | `path` | 验签（报告 v1/v2/v3 schemes） |
| `apk-diff` | `path,other` | 两个 APK 比对 |
| `apk-arsc` | `path,filter?` | 资源表摘要（类型/条目统计） |
| `apk-arsc-find` | `path,key?` | 搜资源条目 |
| `apk-arsc-patch` | `path,key,value,out` | 改字符串资源值写回 |
| `apk-arsc-set` | `path,key,value,out` | 改颜色/尺寸/布尔/整数（kind 指定类型） |
| `apk-arsc-add` | `path,value,name?,out` | 新增一条字符串资源 |
| `apk-arsc-remove` | `path,key,out` | 置空某资源（不是压缩） |
| `apk-dex` | `path` | dex 摘要（类/方法/字符串数） |
| `apk-dex-find` | `path,query` | 搜类或方法（名字片段） |
| `apk-dex-methods` | `path,class` | 列某类的方法与字段 |
| `apk-dex-refs` | `path,query` | 字符串被谁引用（类::方法@偏移） |
| `apk-dex-callers` | `path,symbol` | 谁调用了某方法 |
| `apk-dex-insns` | `path,class,method?` | 方法指令摘要（invoke/字段引用） |
| `elf` | `path` | ELF 头/段表/PT_LOAD 与 bias |
| `elf-sections` | `path` | 节表（名字/地址/大小） |
| `elf-symbols` | `path,symbol?` | 搜符号（优先已定义） |
| `elf-va` | `path,addr,mode?` | VA↔文件偏移双向换算（别硬编码 va-0x4000） |
| `elf-func` | `path,symbol` | 函数区间与头部字节 |
| `elf-patch` | `path,hex,symbol?,addr?,dry_run?` | 改字节（默认 dry-run） |
| `elf-reloc` | `path` | 重定位表与类型分布/PLT/RELATIVE 计数 |
| `elf-reloc-at` | `path,addr` | 某地址上的重定位 |
| `elf-reloc-sym` | `path,symbol` | 导入符号在哪些 VA 被引用 |


## 经验/上下文

### `recall`（2 个子命令）

- 参数：`sub(lesson|experience), query?, task_type?`
- 何时用：经验/教训检索与预防检查项
- 要点：recall 查通用库；项目内经验走 learn search
- 示例：`{"action":"recall","params":{"query":"导入错误"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `lesson` | `limit?,probe?,query?,task_type?,workspace?` | 检索教训与预防检查项 |
| `experience` | `limit?,probe?,query?,task_type?,workspace?` | 检索历史经验（本机通用库） |

### `learn`（7 个子命令）

- 参数：`sub(capture|search|stats|index|govern|prune|maintain), task?, query?, task_type?, workspace?`
- 何时用：经验沉淀与自有经验 RAG（沉淀→索引→检索/治理）
- 要点：同分时 learn 优先于 recall；capture 会自动索引
- 示例：`{"action":"learn","params":{"sub":"capture","task":"修完导入错误","result":"ok"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `capture` | `confirm?,fixes?,notes?,project_key?,result?,task_type?,text?,workspace?,limit?` | 沉淀一条经验（任务/结果/修法） |
| `search` | `confirm?,kind?,query,text?,limit?` | 检索自有经验 RAG（同类任务先查） |
| `index` | `confirm?,limit?` | 重建经验索引 |
| `stats` | `confirm?,limit?` | 经验库统计 |
| `govern` | `confirm?,limit?` | 经验治理（去重/降权/淘汰）；无 confirm 只预演 |
| `prune` | `confirm?,keep?,limit?` | 按保留条数裁剪经验库；无 confirm 只预演 |
| `maintain` | `apply?,confirm?,keep?,limit?` | 经验巩固（重建索引→治理→裁剪→报告）；无 apply 只预演 |

### `context`（8 个子命令）

- 参数：`sub(add|search|pack|stats|build|resume|boost|round), text?, facts?, query?, workspace?, budget_chars?, round_no?`
- 何时用：跨会话事实账本 + 上下文重建包（round 把本轮压成可粘贴块；build/resume/boost 补上下文）
- 要点：账本是跨会话的：压缩/重启后先 resume 恢复，再干活；facts 按 priority 0(最要紧)~3 排
- 示例：`{"action":"context","params":{"sub":"round","round_no":7,"facts":["改 A.py:12","pytest 退出码 0，1604 passed"]}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `add` | `budget_chars?,facts?,limit?,query?,round_no?,text?,workspace?,queries?` | 写入关键事实到账本 |
| `search` | `budget_chars?,facts?,limit?,queries?,query?,text?,workspace?` | 检索账本里的历史事实 |
| `pack` | `budget_chars?,facts?,limit?,queries?,query?,text?,workspace?` | 多查询检索后按预算打包成可粘贴块 |
| `stats` | `budget_chars?,facts?,limit?,queries?,query?,text?,workspace?` | 账本统计（条数/优先级/来源） |
| `build` | `budget_chars?,facts?,limit?,query?,round_no?,text?,workspace?,queries?` | 重建上下文块（无 round_no 时全量） |
| `resume` | `budget_chars?,facts?,limit?,query?,round_no?,text?,workspace,queries?` | 恢复上一轮上下文（压缩/重启后先用） |
| `boost` | `budget_chars?,facts?,limit?,query,round_no?,text?,workspace?,queries?` | 给当前上下文补重点（query 指定主题） |
| `round` | `budget_chars?,facts,limit?,query?,round_no?,text?,workspace?,queries?` | 把本轮压成可粘贴块（facts 必给，round_no 标轮次） |


## 本机/视觉

### `vision`（4 个子命令）

- 参数：`sub(status|screenshot|review|page), image?, url?`
- 何时用：截图与视觉评审（无 VLM 时诚实失败）
- 要点：没给 image 时评审的是当前屏幕，结论会点明——别把它当成你那张图的结论
- 示例：`{"action":"vision","params":{"sub":"screenshot"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `status` | `—` | 本机视觉链路是否可用（pc sidecar + 多模态端点） |
| `screenshot` | `out?` | 截当前屏幕到文件 |
| `review` | `image?,url?,question?,out?` | 视觉评审（没给 image 时评审的是当前屏幕） |
| `page` | `url?,question?,out?` | 网页截图评审 |

### `computer`（0 个子命令）

- 参数：`action(pc 工具名), params?, allow_dangerous?`
- 何时用：本机屏幕/窗口/键鼠（危险动作需显式放行）
- 要点：action 取 pc 工具名：screen_info/window_list/window_focus/screen_screenshot/vision_inspect/keyboard_type/keyboard_key/mouse_click/mouse_move/pc_status；pc 参数放 params.params{} 里（如 {"title":"记事本"}、{"x":100,"y":200}），键盘动作前必须先 window_focus 且 verified=true
- 示例：`{"action":"computer","params":{"action":"screen_info"}}`


## 元信息

### `capability`（0 个子命令）

- 参数：`—`
- 何时用：能力边界：能/不能交付什么
- 示例：`{"action":"capability"}`

### `bridge`（0 个子命令）

- 参数：`probe?`
- 何时用：本机 sidecar（slm/guard/pc）可用性检查
- 示例：`{"action":"bridge"}`

### `help`（0 个子命令）

- 参数：`query?`
- 何时用：查 action 目录与示例（等价 dah_help）
- 示例：`{"action":"help"}`


## 文件/文本/数据

### `file`（16 个子命令）

- 参数：`path?, content?, dest?, pattern?, query?, depth?`
- 何时用：文件读写/列目录/搜索/复制移动删除/打包
- 示例：`{"action":"file","params":{"sub":"read","path":"README.md","lines":40}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `read` | `path,start?,lines?` | 读文本文件（编码自适应/可分段） |
| `write` | `path,content,overwrite?` | 写或覆盖文本（旧文件自动备份） |
| `append` | `path,content` | 追加文本（旧文件自动备份） |
| `list` | `path?,limit?` | 列目录（文件名/大小/类型） |
| `tree` | `path?,depth?` | 目录结构（深度受限） |
| `glob` | `path?,pattern,depth?` | 按 glob 模式查找文件 |
| `search` | `path?,query,pattern?,depth?` | 在文件中搜文本/正则 |
| `stat` | `path` | 文件信息（大小/时间/类型） |
| `hash` | `path,algo?` | 文件哈希 |
| `copy` | `path,dest,overwrite?` | 复制文件（目标已存在需覆盖） |
| `move` | `path,dest,overwrite?` | 移动文件（源进回收站） |
| `delete` | `path,confirm?` | 删除文件/目录（进回收站，需确认） |
| `mkdir` | `path` | 创建目录（幂等） |
| `replace` | `path?,old,new,dry_run?,confirm?` | 批量文本替换（默认 dry-run） |
| `zip` | `path?,dest,overwrite?` | 打包文件/目录为 .zip |
| `compare` | `path,other` | 比较两个文本文件 |

### `text`（10 个子命令）

- 参数：`text?, file?, text2?, pattern?, replacement?, op?, format?, vars?, to?`
- 何时用：文本统计/差异/正则/替换/抽取/行处理/排版/编码/模板/表格转换
- 示例：`{"action":"text","params":{"sub":"stats","text":"hello world"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `stats` | `text?,file?` | 统计字数/行数/词频/最长行 |
| `diff` | `text,text2?` | 两份文本的逐行 unified 差异 |
| `regex` | `text,pattern,flags?` | 正则匹配并抽取分组 |
| `replace` | `text,pattern,replacement?,count?` | 正则替换（只回结果不落盘） |
| `extract` | `text,kinds?` | 抽取 URL/邮箱/IP/日期/数字/路径/代码块 |
| `lines` | `text,op?,pattern?` | 去重/排序/筛选/截取/合并行 |
| `wrap` | `text,op?,width?` | 换行/缩进/去空行/大小写/全半角 |
| `encode` | `text,format?,direction?` | url/base64/hex/unicode/html/csv 双向转换 |
| `template` | `text,vars?` | 用 {var}/$var/{{var}} 填充模板 |
| `table` | `text,to?` | CSV/TSV/Markdown 表格互转 |

### `data`（9 个子命令）

- 参数：`sub?, text?, file?, jsonpath?, sql?, where?, select?, limit?, from?, to?, out?`
- 何时用：JSON/CSV/YAML/TOML/SQLite 解析、转换、统计、校验
- 要点：sqlite 默认只读；YAML 为内置子集（无锚点/多文档）
- 示例：`{"action":"data","params":{"sub":"json","text":"{\"a\":1}","path":"$.a"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `json` | `text?,file?,path?,indent?` | 解析/查询/格式化/校验 JSON（内置 jsonpath 子集） |
| `csv` | `text?,file?,where?,select?,order?,limit?,out?` | 读取/过滤/排序/聚合/写出 CSV |
| `yaml` | `text?,file?,out?` | 解析/生成 YAML（内置子集） |
| `toml` | `text?,file?,out?` | 解析/生成 TOML（读用 tomllib） |
| `sqlite` | `db?,sql,limit?` | SQLite 只读查询（库须在允许根内） |
| `convert` | `text?,file?,from?,to?,out?` | 结构化格式互转（json/csv/yaml/toml；不传 from 时自动识别并说明依据） |
| `schema` | `text?,file?,rows?` | 推断数据结构与字段类型 |
| `validate` | `text?,file?,kind?` | 校验格式（json/yaml/toml/csv，报行列） |
| `query` | `rows?,text?,where?,select?,order?,limit?,group?` | 对行数据做 where/select/order/limit/group |


## 网络/系统/时间

### `net`（8 个子命令）

- 参数：`url|urls?, query?, queries?, engines?, body|json|form?, headers?, timeout?, limit?, full?`
- 何时用：联网搜索/HTTP/网页正文/接口/下载（仅 http/https）
- 示例：`{"action":"net","params":{"sub":"get","url":"https://example.com"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `get` | `url,headers?,timeout?` | 发 GET 请求，返回状态/响应头/正文预览 |
| `post` | `url,body?,json?,form?,headers?` | 发 POST 请求（form/json/raw 三种 body） |
| `head` | `url,headers?,timeout?` | 只取状态码与响应头（不下正文） |
| `download` | `url,out,timeout?` | 下载 URL 到文件（必须落在允许根内） |
| `html` | `url,full?,timeout?,limit?` | 抓网页并转纯文本（去标签/实体解码/压空白） |
| `links` | `url,timeout?,limit?` | 提取网页标题/链接/表格行 |
| `api` | `urls,expect?,timeout?` | 多 URL 顺序探活并断言期望状态码 |
| `search` | `query?,queries?,limit?,engines?,apis?` | 联网检索：多源并发融合，返回带来源的排序候选；queries 数组一次多组并发 |

### `sys`（9 个子命令）

- 参数：`sub?, query?, port?, prefix?, names?, argv?, text?, cwd?, timeout?`
- 何时用：系统信息/磁盘/内存/进程/端口/环境变量/命令执行/剪贴板
- 要点：exec 走 proc.run（shell=False + 白名单/黑名单，shell 内建如 echo/dir 没有独立 exe 不可直启）；env 默认打码（正文与 data 都打码）；clip 仅 Windows
- 示例：`{"action":"sys","params":{"sub":"port","port":8092}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `info` | `—` | 系统概览（OS/CPU/内存/磁盘/Python/主机名） |
| `disk` | `path?` | 磁盘空间（各分区） |
| `mem` | `—` | 内存占用（总量/可用/占用率） |
| `proc` | `query?,limit?` | 进程列表/按名字过滤（按内存排序） |
| `port` | `port?,limit?` | 端口监听/占用与 PID 对应 |
| `env` | `prefix?,all?` | 环境变量（密钥类打码，可按前缀过滤） |
| `which` | `names` | 命令路径与版本 |
| `exec` | `argv?,text?,cwd?,timeout?` | 受控执行命令（白名单/超时/输出上限） |
| `clip` | `op?,text?` | 读写剪贴板（Windows） |

### `time`（7 个子命令）

- 参数：`sub?, text?, other?, fmt?, zone?, n?, unit?, expr?, now?`
- 何时用：日期时间解析/格式化/时区/时差/加减/cron/区间
- 要点：所有子命令支持 params.now 固定当前时间；zoneinfo 时区；cron 支持 L(月末)/LW(末工作日)/nW(最近工作日)/nL(最后周n)/n#k(第k个周n)/?，日与周同时限定时按标准 cron 取 OR；没传 sub 时会把「每月最后一个工作日 9 点」这类排期说法自动翻成 cron
- 示例：`{"action":"time","params":{"sub":"diff","text":"2024-01-01","other":"2024-03-01","unit":"day"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `now` | `zone?,fmt?` | 当前时间（本地/UTC/指定时区） |
| `parse` | `text?,zone?` | 解析日期时间字符串/时间戳 |
| `format` | `text?,fmt?,from_zone?,zone?` | 格式化与时区转换 |
| `diff` | `text?,other?,unit?` | 两个时间的差值（毫秒/秒/分/时/天/周/工作日） |
| `add` | `text?,n?,unit?,zone?` | 日期加减（±N 天/周/月/年） |
| `cron` | `expr?,n?,now?` | cron 表达式解析 + 未来 N 次触发（支持 L/LW/nW/nL/n#k/?） |
| `range` | `text?,other?,unit?` | 区间按天/周/月拆分 |


## 媒体/文档

### `media`（8 个子命令）

- 参数：`path, out?, width?, height?, box?, region?, kind?, data?, labels?, title?, algo?`
- 何时用：图片信息/EXIF/调色板/指纹；转码缩放裁剪；纯 stdlib SVG 图表
- 示例：`{"action":"media","params":{"sub":"info","path":"data/demo/ui_demo.png"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `info` | `path` | 图片基本信息（格式/尺寸/位深/透明/帧数） |
| `exif` | `path` | 读 EXIF/元数据（JPEG APP1、PNG eXIf/tEXt） |
| `convert` | `path,out,format?` | 图片转码（PIL 优先；无 PIL 时 PNG↔BMP 无损） |
| `resize` | `path,out,width?,height?,scale?` | 等比/指定尺寸缩放（需 PIL） |
| `crop` | `path,out,box?,x?,y?,w?,h?` | 裁剪 region/box（需 PIL） |
| `palette` | `path,limit?` | 主色/调色板（PNG/GIF/BMP 纯 stdlib；JPEG 需 PIL） |
| `chart` | `kind,data,out?,title?,labels?` | 生成 SVG 图表（bar/line/pie/scatter） |
| `hash` | `path,algo?` | 文件指纹（sha256/md5/sha1） |

### `doc`（8 个子命令）

- 参数：`sub?, path?, rows?, sheet?, out?, text?, columns?, sections?`
- 何时用：Word/Excel/PPT/PDF 读取与 xlsx/docx 生成、表格互转
- 要点：纯 stdlib 读 OOXML；PDF 扫描件/CID 字体不可提取（诚实失败）
- 示例：`{"action":"doc","params":{"sub":"write-xlsx","path":"data/trash/demo.xlsx","rows":[["名称","数量"],["苹果",3]],"sheet":"Sheet1"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `docx` | `path?,max_paras?` | 读 Word：段落/表格/标题 |
| `xlsx` | `path?,sheet?,limit?` | 读 Excel：sheet/单元格/公式缓存值 |
| `pptx` | `path?` | 读 PPT：每页文本/备注 |
| `pdf` | `path?,pages?` | 提取 PDF 文本（可解文本流） |
| `write-xlsx` | `path?,rows?,sheet?,columns?` | 写 Excel（多 sheet/表头） |
| `write-docx` | `path?,title?,sections?` | 写 Word（标题/段落/表格） |
| `md2html` | `text?,path?,out?` | Markdown → HTML（内置子集） |
| `convert` | `path?,from?,to?,out?` | 表格互转（csv/xlsx/json/md） |


## 存储/报告/编排

### `store`（8 个子命令）

- 参数：`sub?, key?, value?, ns?, ttl?, op?, prefix?, limit?`
- 何时用：键值/队列/计数器/临时存储（跨调用记住中间结果）
- 要点：库文件 data/kit_store.db；单值 ≤1MB；TTL 到点即失效（过期键 get 失败、list 不列）；空队列 pop 是失败
- 示例：`{"action":"store","params":{"sub":"set","key":"todo","value":{"a":1},"ttl":3600}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `get` | `key,ns?` | 读取键值（TTL 过期视为不存在） |
| `set` | `key,value,ns?,ttl?` | 写入键值（对象自动 JSON，可设 TTL） |
| `del` | `key,ns?` | 删除键 |
| `list` | `ns?,prefix?,limit?` | 列出键（可按前缀过滤） |
| `queue` | `op,payload?,ns?,limit?` | 队列：push/pop/peek/size |
| `counter` | `op,name?,ns?,delta?` | 计数器：incr/read/set |
| `stats` | `ns?` | 存储统计（命名空间/键数/库大小） |
| `clear` | `ns,confirm?` | 清空命名空间（需 confirm=true） |

### `report`（6 个子命令）

- 参数：`sub?, template?, vars?, rows?, sections?, title?, out?`
- 何时用：模板渲染/表格生成/报告与 README 组装（非生成式）
- 要点：只做模板/骨架，不生成内容；缺变量直接失败
- 示例：`{"action":"report","params":{"sub":"render","template":"# {title}\n{body}","vars":{"title":"日报","body":"全部通过"}}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `render` | `template?,vars?,template_path?,out?` | 模板渲染（{var}/${var}/{{var}}，缺变量报错） |
| `table` | `rows,columns?,fmt?,out?` | 数据转 Markdown/CSV 表格 |
| `report` | `title?,sections?,out?` | 组装结构化报告（标题/摘要/小节/表格/结论） |
| `readme` | `name?,description?,usage?,tree?,out?` | 生成 README 骨架 |
| `changelog` | `entries?,files?,version?,out?` | 生成变更日志（Keep a Changelog 风格） |
| `outline` | `text?,headings?,title?,out?` | 生成文档大纲骨架 |

### `flow`（3 个子命令）

- 参数：`sub?, steps?, action?, items?, continue_on_error?`
- 何时用：确定性多步编排（一次调用跑完一条流水线）
- 要点：steps ≤12；禁止递归 flow；每步 budget 均分。变量写法 ${out名.字段}——导出的是整块 payload，所以写 ${i.data.value} 或 ${i.conclusion}，没有 .out 这一层（写成 ${i.out.data.value} 会取不到字段、按字面量算，虽会警告但白跑一次）；默认子命令是 plan（只预演），要真跑必须显式 sub=run
- 示例：`{"action":"flow","params":{"sub":"run","steps":[{"action":"sys","sub":"info","out":"i"},{"action":"text","sub":"stats","text":"${i.conclusion}"}]}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `plan` | `steps` | 预演步骤（只校验结构，不执行） |
| `run` | `steps?,continue_on_error?` | 顺序执行 steps（变量传递/失败即停） |
| `batch` | `action,items?,sub?` | 同一 action 对多项输入批量执行 |

### `bank`（9 个子命令）

- 参数：`sub?, name?, steps?, params?, kind?, task?, args?, path?, limit?, confirm?`
- 何时用：自造工具沉淀与复用：一次性脚本/流水线固化成下次直接能调的工具
- 要点：配方执行复用 flow（≤12 步、只调 DAH action、不碰 shell）；script 类受 code run 白名单约束
- 示例：`{"action":"bank","params":{"sub":"list"}}`

| 子命令 | 参数面 | 做什么 |
|---|---|---|
| `list` | `query?,limit?` | 已沉淀的自造工具清单（状态/使用次数/成功率） |
| `show` | `name` | 看一个工具的完整定义（参数契约/步骤/统计） |
| `save` | `name,steps,title?,when?,params?,kind?` | 把一条 flow 步骤链沉淀成可复用配方工具 |
| `run` | `name?,task?,args?,budget?` | 执行工具（name+args，或只给 task 自动匹配）；磁盘更新即生效，无需重启 |
| `note` | `path,task?,ok?` | 记录一个「自造工具候选」（模型刚写的脚本，供之后沉淀） |
| `candidates` | `limit?` | 看还没沉淀的候选脚本（同内容重复越多越该沉淀） |
| `promote` | `name` | 把工具标为 stable：进入自动匹配候选与 help 提示 |
| `remove` | `name,confirm?` | 删除工具（进 data/trash，可用 confirm=false 预演） |
| `stats` | `—` | 工具银行统计（按状态/使用量） |


---

合计：32 个 action，188 个子命令。
