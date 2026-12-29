"""legacy action 的**子命令目录**（只有文档，没有 handler）。

为什么需要这个文件
------------------
31 个 action 里有 20 个是 legacy 实现（`decode` / `code` / `context` … 写在
`dah/toolgroup.py` 里），它们的子命令从来没进过 `Registry`。后果很实在：

- `dah_help query=apk` 结构上回不出东西 —— 因为 `REGISTRY.specs` 里没有 decode，
  没有 `Sub` 声明就没有参数面，模型只能看到被折叠的 `apk*`；
- 「参数名打错」的诚实提示（`kit.track`）也接不上：它按声明的参数名判断，
  legacy 家族一个都没声明，于是只能沉默；
- 结果就是知识只能硬写进常驻提示（`~/.dsh/AGENTS.md` §10 里那张 4,000 字的表），
  每轮都要付费，而且改一次要人肉同步两处。

这里把**权威来源**搬成声明：子命令名单与必需参数都对着代码里的
`DECODE_SUBS` / `APK_SUBS` / `ELF_SUBS` / `APK_REQUIRED` / `APK_EXTRA_REQUIRED` /
`ELF_REQUIRED` 抄，`tests/test_legacy_subs.py` 会结构性核对，漂移直接报错。

口径（避免「声明了但其实不需要」的谎）
--------------------------------------
`Sub.args` 里**带 `?` 的才是可选**，不带就是必需。这里只把「代码里真的会先校验并在
缺参时拒绝」的参数标成必需，其余一律带 `?`。

新增 legacy 子命令时：在 `toolgroup.py` 的 `*_SUBS` 里加名 → 来这里加一行声明，
测试会拦住只做一半的改动。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .spec import Sub

__all__ = ["LEGACY", "SubGroup", "group", "spec_index"]


@dataclass(frozen=True, slots=True)
class SubGroup:
    """一个 legacy action 的子命令目录（`Spec` 的文档子集，不带 handler）。"""

    name: str
    subs: tuple[Sub, ...]
    notes: str = ""

    @property
    def sub_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.subs)

    @property
    def arg_words(self) -> tuple[str, ...]:
        """legacy 家族没有独立的族级参数词表（参数面都在 Sub 上）。"""
        return ()

    def sub(self, name: str) -> Sub | None:
        for item in self.subs:
            if item.name == name:
                return item
        return None


def group(name: str, rows: str, *, notes: str = "") -> SubGroup:
    """把「一行一个子命令」的紧凑文本解析成 `SubGroup`。

    行格式：`名字<TAB>参数面<TAB>说明`；参数面留空表示不需要参数。
    用紧凑文本是为了让这份目录可读、可 diff —— 44 个子命令写成 dataclass
    字面量会有 200 行噪音，看不出哪两个相邻条目其实该合并。
    """
    subs: list[Sub] = []
    for raw in rows.strip().splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 3:
            raise ValueError(f"{name}: 目录行必须三段（名字|参数面|说明）：{line!r}")
        subs.append(Sub(name=parts[0], when=parts[2], args=parts[1]))
    return SubGroup(name=name, subs=tuple(subs), notes=notes)


# --------------------------------------------------------------------------- #
# decode：解包/解码/编码识别/加壳与二进制取证；APK 改包；安卓 .so（ELF）
# `when` 用短句（help 一行展示），前缀只用于前缀命中检索，不必重复
# --------------------------------------------------------------------------- #
DECODE = group(
    "decode",
    """
auto|path?, text?, hex?|自动识别编码并解一步（起手用）
detect|path?, text?, hex?|判类型/编码，不解码
decode|path?, text?, hex?, chain?|按指定编码解码（base64/hex/url…）
strings|path?, filter?|提可读字符串（可过滤）
entropy|path?|熵与加壳判断
xor|path?, text?, hex?|单字节 XOR 爆破找明文
hash|path?, text?|识别哈希类型或算摘要
archive|path?, name?|列/解压缩包（zip/gz/tar…）
bin|path?|二进制结构预览（魔数/头/段）
pyc|path?|pyc/marshal 结构与反编译线索
png|path?|PNG 块结构与隐藏数据
pdf|path?|PDF 结构（不 OCR）
jwt|text?|JWT 解码（不验签）
technique|path?, text?|编码链技巧：该先试什么
apk|path|解清单（包名/版本/权限/组件）
apk-list|path, filter?|列条目（按大小/类型）
apk-read|path, name|读某个条目（axml 转可读）
apk-extract|path, out|解包到目录
apk-replace|path, changes, out|替换条目内容（改包）
apk-repack|path, out|重打包 zip（不签名）
apk-sign|path, out|v1+v2 重签
apk-verify|path|验签（报告 v1/v2/v3 schemes）
apk-diff|path, other|两个 APK 比对
apk-arsc|path, filter?|资源表摘要（类型/条目统计）
apk-arsc-find|path, key?|搜资源条目
apk-arsc-patch|path, key, value, out|改字符串资源值写回
apk-arsc-set|path, key, value, out|改颜色/尺寸/布尔/整数（kind 指定类型）
apk-arsc-add|path, value, name?, out|新增一条字符串资源
apk-arsc-remove|path, key, out|置空某资源（不是压缩）
apk-dex|path|dex 摘要（类/方法/字符串数）
apk-dex-find|path, query|搜类或方法（名字片段）
apk-dex-methods|path, class|列某类的方法与字段
apk-dex-refs|path, query|字符串被谁引用（类::方法@偏移）
apk-dex-callers|path, symbol|谁调用了某方法
apk-dex-insns|path, class, method?|方法指令摘要（invoke/字段引用）
elf|path|ELF 头/段表/PT_LOAD 与 bias
elf-sections|path|节表（名字/地址/大小）
elf-symbols|path, symbol?|搜符号（优先已定义）
elf-va|path, addr, mode?|VA↔文件偏移双向换算（别硬编码 va-0x4000）
elf-func|path, symbol|函数区间与头部字节
elf-patch|path, hex, symbol?, addr?, dry_run?|改字节（默认 dry-run）
elf-reloc|path|重定位表与类型分布/PLT/RELATIVE 计数
elf-reloc-at|path, addr|某地址上的重定位
elf-reloc-sym|path, symbol|导入符号在哪些 VA 被引用
""",
    notes="APK 改包四步 apk-replace→apk-repack→apk-sign→apk-verify；ELF 地址换算走 elf-va；不破解密码/不绕 DRM",
)

# --------------------------------------------------------------------------- #
# code：代码读写/检索/跑测试。params 由 `data/audit_legacy_params.py` 从 AST 抽出
# （分支内读到的 + 通用 4 个），必需参数只信「代码自己点名」的那几个。
# --------------------------------------------------------------------------- #
CODE = group(
    "code",
    """
map|limit?,max_depth?,path?,paths?,workspace?|工作区结构地图（文件/行数/入口）
read|end?,limit?,start?,path?,paths?,workspace?|读文件片段（可给 start/end 行范围）
explain|end?,limit?,start?,path?,paths?,workspace?|解释文件或符号（签名/文档/参数/复杂度）
search|context?,count_only?,glob?,lang?,limit?,query?,regex?,word?,path?,paths?,workspace?|全文或正则检索（带上下文、按相关性排序）
symbols|lang?,limit?,query?,path?,paths?,workspace?|多语言符号索引（定义文件名与行号）
write|content?,overwrite?,text?,verify?,path?,paths?,workspace?,limit?|整文件写入（备份+语法校验+失败回滚）
patch|anchor?,occurrence?,replacement?,verify?,path?,paths?,workspace?,limit?|按锚点局部替换（不整文件重写）
test|extra_args?,path?,paths?,target?,tb?,workspace?,limit?|跑 pytest（paths 传文件列表，计数读 junit）
trace|context?,text?,traceback?,path?,paths?,workspace?,limit?|traceback 定位出错帧与源码行
refs|limit?,symbol?,path?,paths?,workspace?|找定义/调用/测试引用
run|path,paths?,workspace?,limit?|执行脚本（exit code + 关键输出）
apply|allow_offset?,create_new?,diff?,dry_run?,path?,paths?,workspace?,limit?|应用 unified diff（先 dry_run 预览）
lint|max_items?,path?,paths?,workspace?,limit?|静态检查（ruff/flake8 或内置 AST）
""",
    notes="test 用 paths 传文件列表（默认 300s；超时会明说「没跑完」，不算通过）；改代码先 search/symbols 定位再 patch/apply",
)

# --------------------------------------------------------------------------- #
# context / bigproject / learn / spec / recall：子命令名此前只写在 ACTION_DOC 散文里
# --------------------------------------------------------------------------- #
CONTEXT = group(
    "context",
    """
add|budget_chars?,facts?,limit?,query?,round_no?,text?,workspace?,queries?|写入关键事实到账本
search|budget_chars?,facts?,limit?,queries?,query?,text?,workspace?|检索账本里的历史事实
pack|budget_chars?,facts?,limit?,queries?,query?,text?,workspace?|多查询检索后按预算打包成可粘贴块
stats|budget_chars?,facts?,limit?,queries?,query?,text?,workspace?|账本统计（条数/优先级/来源）
build|budget_chars?,facts?,limit?,query?,round_no?,text?,workspace?,queries?|重建上下文块（无 round_no 时全量）
resume|budget_chars?,facts?,limit?,query?,round_no?,text?,workspace,queries?|恢复上一轮上下文（压缩/重启后先用）
boost|budget_chars?,facts?,limit?,query,round_no?,text?,workspace?,queries?|给当前上下文补重点（query 指定主题）
round|budget_chars?,facts,limit?,query?,round_no?,text?,workspace?,queries?|把本轮压成可粘贴块（facts 必给，round_no 标轮次）
""",
    notes="账本是跨会话的：压缩/重启后先 resume 恢复，再干活；facts 按 priority 0(最要紧)~3 排",
)

BIGPROJECT = group(
    "bigproject",
    """
state|workspace|项目状态快照（进度/里程碑/缺口）
resume|workspace|断点续跑（读状态给出下一步）
impact|changed?,workspace|改动影响面（哪些文件/测试受影响）
scale|kind?,modules?,spec_path?,workspace?|规模规划（拆层/拆任务）
rename|apply?,new,old,workspace?|符号改名（默认只预览，apply=true 才落盘）
""",
    notes="默认只预览；rename 要 apply=true 才写盘",
)

LEARN = group(
    "learn",
    """
capture|confirm?,fixes?,notes?,project_key?,result?,task_type?,text?,workspace?,limit?|沉淀一条经验（任务/结果/修法）
search|confirm?,kind?,query,text?,limit?|检索自有经验 RAG（同类任务先查）
index|confirm?,limit?|重建经验索引
stats|confirm?,limit?|经验库统计
govern|confirm?,limit?|经验治理（去重/降权/淘汰）；无 confirm 只预演
prune|confirm?,keep?,limit?|按保留条数裁剪经验库；无 confirm 只预演
maintain|apply?,confirm?,keep?,limit?|经验巩固（重建索引→治理→裁剪→报告）；无 apply 只预演
""",
    notes="同分时 learn 优先于 recall；capture 会自动索引",
)

SPEC = group(
    "spec",
    """
intent|context?,answers?,out?,spec_path?,text?|需求澄清（歧义点/缺失项）
clarify|limit?,context?,answers?,out?,spec_path?,text?|把追问收敛成确认书
spec|context?,answers?,out?,spec_path?,text?|生成规格确认书（需求不够明确会拒绝冻结）
plan|spec_path,context?,workspace?,answers?,out?,text?|把规格拆成任务 DAG
""",
    notes="输出可直接喂给 deliver/bigproject",
)

RECALL = group(
    "recall",
    """
lesson|limit?,probe?,query?,task_type?,workspace?|检索教训与预防检查项
experience|limit?,probe?,query?,task_type?,workspace?|检索历史经验（本机通用库）
""",
    notes="recall 查通用库；项目内经验走 learn search",
)

VISION = group(
    "vision",
    """
status||本机视觉链路是否可用（pc sidecar + 多模态端点）
screenshot|out?|截当前屏幕到文件
review|image?,url?,question?,out?|视觉评审（没给 image 时评审的是当前屏幕）
page|url?,question?,out?|网页截图评审
""",
    notes="没给 image 时评审的是当前屏幕，结论会点明——别把它当成你那张图的结论",
)

#: legacy action → 子命令目录（只用于 help / 参数面 / 打错参数提示）
LEGACY: Mapping[str, SubGroup] = {
    DECODE.name: DECODE,
    CODE.name: CODE,
    CONTEXT.name: CONTEXT,
    BIGPROJECT.name: BIGPROJECT,
    LEARN.name: LEARN,
    SPEC.name: SPEC,
    RECALL.name: RECALL,
    VISION.name: VISION,
}


def spec_index(registry_specs: Mapping[str, object] | None = None) -> dict[str, object]:
    """合并「kit 家族 + legacy 目录」的查询索引（help/参数面/命中检索共用一份）。"""
    index: dict[str, object] = dict(registry_specs or {})
    for name, item in LEGACY.items():
        index.setdefault(name, item)
    return index
