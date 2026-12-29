# DAH Kit 家族模块契约（v1.0，冻结）

> 读者：实现 11 个能力家族的开发者 / 测试 / 文档。
> 目标：31 个 top-level action、~100 个子命令，**schema 恒定 ~400 token**，纯 stdlib 可跑，
> 每个家族独立可测、可换、可降级。任何与本文件冲突的实现都按本文件改。

## 0. 一句话架构

```
toolgroup.dispatch(action, task, params, budget)
  ├─ 20 个老 action（v0.7 原样保留）
  └─ kit.REGISTRY.call(action, ...)         ← 本契约新增的 11 个家族
        ├─ sub 归一化（空→默认子命令；别名→canonical）
        ├─ 未知 sub → 诚实失败 + 近似候选（difflib）
        ├─ handler(sub, task, params, budget) → payload
        └─ 异常兜底 → 可读失败（绝不炸协议层）
```

元数据（SPEC）是**单一事实来源**：schema 的 enum、`dah_help` 目录、自动路由关键词、
`capability` 报告全部由此生成。加能力 = 加一个家族模块 + 在 `kit/__init__.py` 的
`FAMILY_MODULES` 里登记（登记由 Lead 做，你只管自己的文件）。

## 1. 你要交付什么

| 文件 | 归属 | 说明 |
|---|---|---|
| `dah/kit/<family>.py` | 你 | 模块级 `SPEC: Spec` + `run(sub, task, params, budget) -> payload` |
| `tests/test_kit_<family>.py` | 你 | pytest，≥10 个用例，含失败路径 |
| 不碰其它文件 | — | `toolgroup.py`、`kit/spec.py`、`kit/result.py`、`kit/safety.py`、`kit/proc.py`、`kit/optdep.py`、`kit/__init__.py` 都由 Lead 拥有；需要改就发消息给 Lead |

## 2. 模块骨架（照抄）

```python
"""dah/kit/fsops.py — 文件系统家族：读/写/列/搜/复制/删除/打包（全部走安全门禁）。"""

from __future__ import annotations

from typing import Any

from . import result as R
from . import safety
from .spec import Spec, Sub

SPEC = Spec(
    name="file",
    subs=(
        Sub("read", "读文本文件（编码自适应/可分段）", "path, start?, lines?"),
        Sub("write", "写或覆盖文本（旧文件自动备份）", "path, content, overwrite?"),
        # …默认子命令必须是只读/幂等，放第一个
    ),
    when="文件读写/列目录/搜索/复制移动删除/打包",
    args="path?, content?, dest?, pattern?, query?, depth?",
    example='{"action":"file","params":{"sub":"read","path":"README.md","lines":40}}',
    keywords={"读文件": 3, "写文件": 3, "列目录": 3, "文件信息": 3, "查找文件": 3},
    module=__name__,
    cost="fast",
    safety=("fs:read", "fs:write", "fs:delete"),
)


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    handler = _SUB.get(sub)
    if handler is None:  # 理论上 registRY 已拦住，双保险
        return R.fail(f"file 不支持 {sub}", next_="dah_help query=file 看子命令")
    return handler(task, params, budget)


def _read(task, params, budget):
    path, why = safety.resolve_read(params.get("path") or task, params)
    if path is None:
        return R.fail(why, next_='如 {"sub":"read","path":"README.md"}')
    text, encoding, cut = R.read_text(path)
    # …只返回结论/关键行/下一步，长内容进 data（toolgroup 会落盘明细）
    return R.ok(f"读了 {R.rel(path)}（{len(text)} 字符, {encoding}", key=..., data={...})
```

**硬规则**

1. `SPEC.name` 必须等于文件名去掉 `ops`/`info` 后的 action 名（`fsops`→`file` 由 Lead 在注册时对齐；
   以本契约 §5 的命名表为准）。
2. 默认子命令（`subs[0]`）**只能读/只能算**，绝不写盘、绝不发请求、绝不执行命令。
3. import 期零 I/O、零网络、零大文件读取；重活放 handler 里。
4. 不 `print()`、不 `sys.exit()`、不 `logging.basicConfig()`；handler 通过返回值说话。
5. 只用自己的文件；不改别人的模块、不改 `tests/` 里别人的测试。
6. **`Sub.args` 是参数面声明，格式受 `validate()` 强制**（正则 `^([a-z][a-z0-9_]{0,23})(\?)?$`）：
   - 逗号分隔，`名字` = 必需、`名字?` = 可选；**不要写空格占位、不要 `—`、不要 `a|b` 分组、不要 `box/x,y`**；
   - 子命令确实不需要参数时留**空串**（`""`），不要编一个占位符；
   - 这份声明是模型查「该传哪个参数名」的**唯一**来源（`dah_help query=<家族|参数名>` 直接展示它），
     同时被 `toolgroup` 用来把「参数名写错 → 没被读到」变成一句显式提示
     （`提示：参数 max_lines 未被读取，可能想用 lines`）。写错的后果是**模型照 help 传了却静默按默认值跑**，
     所以格式漂移必须让 `kit.validate()` 失败，而不是"看起来差不多就行"。
   - 家族级 `Spec.args` 允许 `url|urls?` 这种「多选一」写法（只用于按词反查，不做 schema 校验），
     但子命令级不要用 `|`。

## 3. payload 规则（`R.ok` / `R.fail`）

```python
R.ok("结论一句话（≤120 字，动词开头，带关键数字）",
     key=["关键信息 1（≤100 字）", …],        # ≤12 行，超了 R.table 折叠
     evidence=["证据/来源/命令输出摘要"],      # ≤6 条
     next_="下一步建议（永远给，尤其在 ok=False 时）",
     data={...})                              # 结构化明细，供 log/后续步骤用
R.fail("为什么失败（具体到缺什么/错在哪）", next_="怎么补", key=[...], data={...})
```

- `conclusion` 里放**结论**，不要把调试过程、堆栈、整段原文塞进去；
- `ok=False` 必须诚实（缺参数/缺依赖/策略拒绝/不支持）并给出 `next_`，**不许把失败写成完成**；
  `ok=True` 时 `next_` 可选：只有确实存在值得做的下一步才写（空串会被 toolgroup 省略，
  这是刻意的 token 经济——「下一步：无」对模型没有任何信息量）；
- 数字统一用 `R.num/R.size/R.pct/R.duration`；表格用 `R.table()`（**不要再自己加 "· " 前缀**，
  toolgroup 会给每条 key 行加）；列表用 `R.bullets()`；
- 单条 key ≤ 100 字，`R.clip/R.one_line` 处理过长文本；明细放 `data`。

## 4. 安全规则（违反会 fail 掉验收）

| 场景 | 必须用 | 禁止 |
|---|---|---|
| 读文件 | `safety.resolve_read(path, params)` | 直接 `open()` 任意路径 |
| 写文件 | `safety.resolve_write(path, params)` | 写到允许根之外 |
| 删除 | `safety.trash(path)`（进回收站） | `os.remove` / `shutil.rmtree` 直接删 |
| 子进程 | `proc.run(argv, ...)` | `subprocess` 裸调、`shell=True` |
| HTTP | `safety.check_url(url)` + `urllib.request`（超时+大小上限） | `requests`、无上限读取 |
| 输出含密钥 | `safety.redact(text)` | 把 token/私钥原样回传 |
| 大文件 | `safety.MAX_*` 上限 + 截断提示 | 一次读进内存 |

另外：**只有在 `netops` 里才能联网**；其它家族要取网页就走 `kit` 的 dispatcher 调 `net`
（见 flow 示例），或明确拒绝。

## 5. 11 个家族的定义（名字/子命令/关键词已分配，照用，不要自创冲突词）

> 关键词是路由契约：**同一个词 + 同一个权重只能属于一个家族**（`Registry.validate()` 会报错）。
> 需要新词就加，但要先跑 `python -m dah.kit.check`（Lead 会提供）确认不撞车。

### 5.1 `file`（文件系统，`fsops.py`）
subs：`read`(默认) `write` `append` `list` `tree` `glob` `search` `stat` `hash` `copy` `move` `delete` `mkdir` `replace` `zip` `compare`
关键词：读文件3 写文件3 列目录3 目录结构3 文件列表3 保存到3 追加内容3 复制文件3 移动文件3 重命名文件3 删除文件3 查找文件3 找文件3 文件信息3 文件大小3 批量替换3 打包3 压缩文件3 文件路径2 建目录2 新建文件3
安全：fs:read fs:write fs:delete　成本：fast
边界：`unzip` 不做（解包归 `decode`）；`delete` 必须 `confirm=true` 且进回收站；单次删除 ≤200 个。

### 5.2 `text`（文本处理，`textops.py`）
subs：`stats`(默认) `diff` `regex` `replace` `extract` `lines` `wrap` `encode` `template` `table`
关键词：正则3 正则表达式3 文本处理3 统计字数3 字数3 行数3 去重3 大小写3 文本替换3 替换文本3 抽取3 提取url3 提取邮箱3 转义3 编码转换3 unicode转义3 文本差异3 diff3 两个文件差异3 模板2 占位符2 排版3 缩进3 分列3 对齐2 排序2
安全：无（纯内存）　成本：fast
边界：单次处理 ≤400k 字符；`replace` 不落盘（落盘归 `file.replace`）。

### 5.3 `data`（结构化数据，`dataops.py`）
subs：`json`(默认) `csv` `yaml` `toml` `sqlite` `convert` `schema` `validate` `query`
关键词：json3 csv3 yaml3 toml3 解析json3 json路径3 jsonpath3 查询语句3 sql3 sqlite3 建表3 字段类型3 数据结构3 格式校验3 数据清洗3 csv转json3 json转csv3 聚合分组3 透视表3 校验json3
安全：fs:read　成本：fast
边界：`sqlite` 默认只读（`readonly` 参数可写，仅 DATA_DIR/CWD 内的库）；YAML 用内置子集（无锚点/多文档，超纲要诚实说明）。

### 5.4 `net`（HTTP/网页/联网搜索，`netops.py`）
subs：`get`(默认) `post` `head` `download` `html` `links` `api` `search`
关键词：发请求3 http请求3 https3 get请求3 post请求3 调接口3 接口测试3 下载文件3 抓取网页3 网页正文3 html转文本3 提取链接3 解析html3 状态码3 请求头3 探活3 联网搜索3 联网检索3 网络搜索3 web搜索3 搜索网页3 搜一下3 websearch3
安全：net:http　成本：medium
边界：只 http/https；响应 ≤8MB；超时默认 15s；云 metadata 地址硬拒；`download` 只能写允许根；
`search` 只读，端点为 `search/DEFAULT_ENDPOINT`（本机 SearXNG）与 `search/apis.py` 的官方 API 白名单，
带 TTL 缓存（`search/cache.py`），失败按 `degraded`/`errors` 如实降级，不伪造结果。

### 5.5 `sys`（系统，`sysinfo.py`）
subs：`info`(默认) `disk` `mem` `proc` `port` `env` `which` `exec` `clip`
关键词：系统信息3 内存占用3 磁盘空间3 进程列表3 端口占用3 环境变量3 命令路径3 执行命令3 跑命令3 剪贴板3 复制到剪贴板3 主机名3 cpu3
安全：sys:info proc:spawn clipboard　成本：fast
边界：`exec` 走 `proc.run`（白名单+黑名单+超时≤120s+输出≤200KB）；`env` 默认打码密钥类变量。

### 5.6 `time`（时间，`timeops.py`）
subs：`now`(默认) `parse` `format` `diff` `add` `cron` `range`
关键词：现在几点3 当前时间3 时区3 时间戳3 日期格式3 格式化日期3 解析日期3 相差几天3 几天后3 日期加减3 cron3 定时表达式3 周几3 工作日3
安全：无　成本：fast
边界：用 `zoneinfo`（stdlib），未知时区诚实失败；cron 支持 5 段标准文法（不支持 `@reboot` 语义）。

### 5.7 `media`（图片/图表，`mediaops.py`）
subs：`info`(默认) `exif` `convert` `resize` `crop` `palette` `chart` `hash`
关键词：图片信息3 图片尺寸3 图片格式3 转换图片3 压缩图片3 缩略图3 裁剪图片3 旋转图片3 exif3 主色3 取色3 柱状图3 折线图3 饼图3 散点图3 生成图表3 图片指纹3
安全：media:decode fs:write　成本：medium
边界：PNG/JPEG/GIF/BMP **纯 stdlib** 解析（info/exif/palette/hash 全部可跑）；`convert/resize/crop` 有 PIL 就高质量，没 PIL 时 PNG↔BMP 无损可做、JPEG 重编码诚实报"需要 PIL"；`chart` 输出 SVG（不依赖 matplotlib）。

### 5.8 `doc`（Office/PDF，`docops.py`）
subs：`docx`(默认) `xlsx` `pptx` `pdf` `write-xlsx` `write-docx` `md2html` `convert`
关键词：word文档3 docx3 excel3 xlsx3 ppt3 pptx3 pdf文本3 提取pdf3 读excel3 写excel3 生成excel3 幻灯片3 markdown转html3 md转html3 文档转3 表格转3
安全：doc:read fs:write　成本：medium
边界：全部 zip+XML 纯 stdlib（xlsx/docx/pptx）；PDF 只提**能解的**文本流（CID/扫描件诚实报"不可提取"）；写 xlsx/docx 用最小 OOXML，Excel/Word 能打开。

### 5.9 `store`（键值/队列，`storeops.py`）
subs：`get`(默认) `set` `del` `list` `queue` `counter` `stats` `clear`
关键词：键值3 存起来3 缓存3 计数器3 队列3 任务队列3 临时存储3 草稿3 kv3 存一下3
安全：state:write　成本：fast
边界：SQLite 存 `DATA_DIR/kit_store.db`；TTL 惰性过期；单值 ≤1MB；命名空间参数 `ns`（默认 default）。

### 5.10 `report`（报告/组装，`reportops.py`）
subs：`render`(默认) `table` `report` `readme` `changelog` `outline`
关键词：生成报告3 写报告3 周报3 报告文档3 渲染模板3 填充占位符3 表格生成3 readme3 变更日志3 changelog3 大纲3 文档骨架3 输出组装3 组装文本3
安全：无　成本：fast
边界：这是"输出组装层"（非生成式）：只做模板/表格/骨架，不编内容；缺变量直接报缺哪个。

### 5.11 `flow`（编排，`flowops.py`）
subs：`plan`(默认) `run` `batch`
关键词：流水线3 编排3 批量执行3 多步3 依次执行3 串起来3 管道3 组合调用3 工作流3 分步3
安全：proc:spawn（间接）　成本：slow
边界：`steps` ≤12 步；`run` 通过 `kit.dispatcher()` 调其它 action（一次调用跑完多步，省 token 的大杀器）；
任一步 `ok=false` 默认停止（`continue_on_error=true` 继续）；变量用 `$out`/`${out.field}` 从上一步 `data` 取值。

## 6. 测试要求（`tests/test_kit_<family>.py`）

1. ≥10 个用例：正常路径 + 缺参 + 非法输入 + 策略拒绝 + 一次真实文件/数据往返；
2. 临时文件一律 `tmp_path`；**禁止写真实 `data/`**（需要 DATA_DIR 的用 `monkeypatch.setenv("DAH_DATA_DIR", str(tmp_path))` 后 `importlib.reload(paths)` 或直接传 `params.workspace`）；
3. 断网：唯一允许网络的是 `net` 家族测试，且必须起本地 `http.server`（`threading.Thread` + 端口 0），不许打公网；
4. 断言 payload 形状：`ok` 是 bool、`conclusion` 非空、失败时 `next` 非空；
5. 不 sleep、不依赖当前时间（时间相关用固定 `now` 参数）；
6. 跑法：`python -m pytest tests/test_kit_<family>.py`（仓库 `addopts=-q`，别再加 `-q`）。

## 7. 自检（提交前必跑，贴输出）

```powershell
cd <repo-root>
python -c "from dah.kit import fsops; print(fsops.SPEC.validate())"          # 期望 []
python -m pytest tests/test_kit_fsops.py                                     # 期望全过
python -c "from dah.kit import fsops; import json; print(json.dumps(fsops.run('read', '', {'path':'README.md','lines':5}, 600), ensure_ascii=False)[:400])"
python -m dah.kit.check                                                      # 注册表全局自检（其它家族可能还没落地，missing 属正常）
```

**报告格式**（回给 Lead，<=15 行）：家族名 / 子命令数 / 新增文件 / 测试数（passed）/ 关键边界（1~2 条）/
踩坑（有就写）/ 未实现项（诚实列）。

## 8. 性能红线

- 单次 handler 常规 ≤200ms（`net`/`doc`/`media` 允许 ≤3s 网络或大文件例外，需在 `cost` 标 medium/slow）；
- 不许在 handler 里遍历整个仓库/整盘（`file.search` 用 `MAX_LIST_ENTRIES` 止损，深度 ≤6）；
- 大结果只放 `data`，并给 `R.truncate_list` 截断提示；`key` 行 ≤12。

## 9. 已冻结的公共 API（直接用，别改签名）

```python
from . import result as R      # ok fail clip one_line preview block size num pct duration rel table bullets counter tree now_stamp env_flag env_int env_text truncate_list sniff_encoding read_text is_binary display_path
from . import safety           # MAX_* roots resolve_read resolve_write resolve_exec_dir deny_reason trash redact mask_value check_url is_dangerous_argv clamp_int clamp_bytes safe_name looks_private_key
from . import proc             # run which versions base_env DEFAULT_TIMEOUT MAX_TIMEOUT MAX_OUTPUT_BYTES
from . import optdep           # probe has version load describe degrade_note
from .spec import Spec, Sub, Registry, normalize_payload
```
