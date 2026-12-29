"""dah/apk/elf.py —— ELF（安卓 `.so`）结构解析：段表 / 符号 / VA↔文件偏移 / hex patch 预演。

## 为什么需要它

改安卓 `.so` 时最常见的一步是「把某条指令改掉」，而落地时要回答一个纯机械的问题：
**这个虚拟地址（VA，IDA/Ghidra 里看到的地址）在文件里的偏移是多少？**

手工做法是拿一个 PT_LOAD 的 `p_vaddr - p_offset` 当常量（例如 `off = va - 0x4000`），
一旦文件有两个以上 PT_LOAD、或者换了版本，这个硬编码就静默改错位置——改错一个字节，
`.so` 加载即崩，而且很难看出来。本模块用**权威段表**做映射：

    PT_LOAD: [p_vaddr, p_vaddr + p_filesz) ←→ [p_offset, p_offset + p_filesz)

再配上 section 名、符号名与函数体字节，就能把「改哪、改成什么、改之前长什么样」三件事
说清楚，而不是靠猜。

## 结构（Executable and Linkable Format）

    ELF header: EI_CLASS(32/64) EI_DATA(LE/BE) e_machine e_entry e_phoff e_shoff …
    Program headers(PT_LOAD/PT_DYNAMIC/…): p_offset p_vaddr p_filesz p_memsz p_flags
    Section headers: .text .rodata .data .dynsym .dynstr .dynamic .rela.dyn …
    Symbol table: st_name st_value st_size st_info(bind/type) st_other(visibility) st_shndx
    .dynamic: DT_NEEDED / DT_SONAME / DT_STRTAB / DT_SYMTAB / DT_FLAGS …

## 诚实边界

- **不反汇编**：函数体只给「文件偏移 + 长度 + 原始字节」，不还原指令语义，也不判断某处是不是
  函数入口；要理解指令请用 IDA/Ghidra/llvm-objdump；
- 不做符号还原（C++ 名字保持 mangled 原样）、**不做 demangle**；
- 不解析 `.gnu.version*` / `.relr.dyn` / DWARF 调试信息；
- 不处理内核 ELF 的 program-header 扩展（e_phnum == PN_XNUM 的 sh_info 回退）；
- 大文件按需解析：`info()`/`sections()` 只读头部与表，符号表在真正取用时才扫；
- `patch()` 默认 **dry_run=True**，只报差异不落盘；真写盘需显式 `dry_run=False`，
  且只在目标区间完整落在**可写或可执行**的 PT_LOAD 内时才允许。

重定位（`.rela.dyn` / `.rela.plt` / `.rel.dyn` / `.rel.plt`）只解析**链接期静态表**：
给出「哪个 VA 槽位、哪种类型、引用哪个符号、加数是多少、换到哪个文件偏移」。
它**不**模拟动态链接器，也**不**读运行时 GOT 值——lazy PLT 解析、IFUNC resolver 结果、
`.relr.dyn` 压缩表、Android packed relocations（APS2）都不在范围内。这些都在
`describe()["limits"]` 里如实列出。
"""

from __future__ import annotations

import bisect
import hashlib
import struct
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

__all__ = [
    "ElfError",
    "Elf",
    "info",
    "sections",
    "symbols",
    "find_symbol",
    "list_symbols",
    "resolve",
    "read_func",
    "patch",
    "relocations",
    "reloc_summary",
    "reloc_at",
    "reloc_targets",
    "describe",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
ELF_MAGIC = b"\x7fELF"
#: EI_CLASS
ELFCLASS32 = 1
ELFCLASS64 = 2
#: EI_DATA
ELFDATA2LSB = 1
ELFDATA2MSB = 2
#: e_type
ET_NAMES = {0: "none", 1: "rel", 2: "exec", 3: "dyn", 4: "core"}
#: e_machine（安卓上常见的那几个）
EM_NAMES = {
    3: "i386", 8: "mips", 20: "ppc", 21: "ppc64", 22: "s390",
    40: "arm", 42: "superh", 50: "ia64", 62: "x86_64", 183: "aarch64",
    243: "riscv", 258: "loongarch",
}
#: p_type
PT_NAMES = {
    0: "NULL", 1: "LOAD", 2: "DYNAMIC", 3: "INTERP", 4: "NOTE", 5: "SHLIB",
    6: "PHDR", 7: "TLS", 0x6474E550: "GNU_EH_FRAME", 0x6474E551: "GNU_STACK",
    0x6474E552: "GNU_RELRO", 0x6474E553: "GNU_PROPERTY",
}
PT_LOAD = 1
PT_DYNAMIC = 2
PT_INTERP = 3
PT_NOTE = 4
#: p_flags
PF_X = 0x1
PF_W = 0x2
PF_R = 0x4
#: sh_type
SHT_NAMES = {
    0: "NULL", 1: "PROGBITS", 2: "SYMTAB", 3: "STRTAB", 4: "RELA", 5: "HASH",
    6: "DYNAMIC", 7: "NOTE", 8: "NOBITS", 9: "REL", 10: "SHLIB", 11: "DYNSYM",
    14: "INIT_ARRAY", 15: "FINI_ARRAY", 16: "PREINIT_ARRAY", 17: "GROUP",
    18: "SYMTAB_SHNDX", 0x6FFFFFF6: "GNU_HASH",
    # 0x6ffffffd/0x6ffffffe/0x6fffffff 是 verdef/verneed/versym。
    # 这里曾经整体错位一格（0x6ffffffc→VERDEF、0x6ffffffd→VERNEED），
    # 于是 .gnu.version_d 会被显示成 VERNEED、.gnu.version 因为缺条目显示成 0x6fffffff；
    # 另外 0x6ffffff0 是 DT_VERSYM 的编号，不属于任何 SHT_*，已删除。
    0x6FFFFFFC: "SUNW_SYMINFO", 0x6FFFFFFD: "VERDEF", 0x6FFFFFFE: "VERNEED",
    0x6FFFFFFF: "VERSYM",
}
SHT_SYMTAB = 2
SHT_STRTAB = 3
SHT_DYNAMIC = 6
SHT_NOBITS = 8
SHT_DYNSYM = 11
#: sh_flags
SHF_WRITE = 0x1
SHF_ALLOC = 0x2
SHF_EXECINSTR = 0x4
#: st_info
STB_NAMES = {0: "LOCAL", 1: "GLOBAL", 2: "WEAK", 10: "GNU_UNIQUE"}
STT_NAMES = {
    0: "NOTYPE", 1: "OBJECT", 2: "FUNC", 3: "SECTION", 4: "FILE",
    5: "COMMON", 6: "TLS", 10: "GNU_IFUNC",
}
STT_FUNC = 2
STT_OBJECT = 1
#: st_other
STV_NAMES = {0: "DEFAULT", 1: "INTERNAL", 2: "HIDDEN", 3: "PROTECTED"}
#: d_tag
DT_NAMES = {
    0: "DT_NULL", 1: "DT_NEEDED", 2: "DT_PLTRELSZ", 3: "DT_PLTGOT", 4: "DT_HASH",
    5: "DT_STRTAB", 6: "DT_SYMTAB", 7: "DT_RELA", 8: "DT_RELASZ", 9: "DT_RELAENT",
    10: "DT_STRSZ", 11: "DT_SYMENT", 12: "DT_INIT", 13: "DT_FINI", 14: "DT_SONAME",
    15: "DT_RPATH", 16: "DT_SYMBOLIC", 17: "DT_REL", 18: "DT_RELSZ", 19: "DT_RELENT",
    20: "DT_PLTREL", 21: "DT_DEBUG", 22: "DT_TEXTREL", 23: "DT_JMPREL",
    24: "DT_BIND_NOW", 25: "DT_INIT_ARRAY", 26: "DT_FINI_ARRAY",
    27: "DT_INIT_ARRAYSZ", 28: "DT_FINI_ARRAYSZ", 29: "DT_RUNPATH", 30: "DT_FLAGS",
    32: "DT_PREINIT_ARRAY", 33: "DT_PREINIT_ARRAYSZ", 0x6FFFFEF5: "DT_GNU_HASH",
    0x6FFFFFF0: "DT_VERSYM", 0x6FFFFFF9: "DT_RELACOUNT", 0x6FFFFFFA: "DT_RELCOUNT",
    0x6FFFFFFB: "DT_FLAGS_1", 0x6FFFFFFC: "DT_VERDEF", 0x6FFFFFFE: "DT_VERNEED",
}
DT_NULL = 0
DT_NEEDED = 1
DT_STRTAB = 5
DT_STRSZ = 10
DT_SONAME = 14
DT_RPATH = 15
DT_RUNPATH = 29
DT_FLAGS = 30
#: DT_FLAGS 位
DF_NAMES = {
    0x1: "ORIGIN", 0x2: "SYMBOLIC", 0x4: "TEXTREL", 0x8: "BIND_NOW",
    0x10: "STATIC_TLS",
}
#: 重定位相关的 d_tag（section 表被剥离时靠它们定位重定位表）
DT_PLTRELSZ = 2
DT_SYMTAB = 6
DT_RELA = 7
DT_RELASZ = 8
DT_RELAENT = 9
DT_SYMENT = 11
DT_REL = 17
DT_RELSZ = 18
DT_RELENT = 19
DT_PLTREL = 20
DT_JMPREL = 23
DT_RELACOUNT = 0x6FFFFFF9
DT_RELCOUNT = 0x6FFFFFFA
#: sh_type（重定位表）
SHT_RELA = 4
SHT_REL = 9
#: 重定位语义分类（比类型编号更适合做过滤/判断）
RELOC_CLASS_NAMES = {
    "none": "空重定位（R_*_NONE）",
    "absolute": "绝对地址（写死 VA）",
    "relative": "基址+加数（R_*_RELATIVE，典型指针表）",
    "glob_dat": "导入符号地址/对象（GLOB_DAT）",
    "jump_slot": "PLT 跳转槽（JUMP_SLOT）",
    "copy": "运行时拷贝（COPY）",
    "tls": "线程局部存储（TLS）",
    "irelative": "间接 RELATIVE（加载时由 resolver 计算）",
    "other": "其他体系结构专用类型",
    "unknown": "未收录的类型编号",
}


def _reloc_table(*items: tuple[int, str, str]) -> dict[int, tuple[str, str]]:
    """把 ``(编号, 名字后缀, 语义分类)`` 三元组展开成查表用 dict。"""
    return {number: (name, kind) for number, name, kind in items}


#: 重定位类型表：e_machine -> (符号前缀, {类型编号: (名字后缀, 语义分类)})。
#: 只收录常见体系结构；没收录的机器/编号回退成 ``R_<machine>_<num>``。
RELOC_TYPES: dict[int, tuple[str, dict[int, tuple[str, str]]]] = {
    183: ("AARCH64", _reloc_table(
        (0, "NONE", "none"),
        (257, "ABS64", "absolute"),
        (258, "ABS32", "absolute"),
        (259, "ABS16", "absolute"),
        (260, "PREL64", "other"),
        (261, "PREL32", "other"),
        (262, "PREL16", "other"),
        (275, "ADR_PREL_PG_HI21", "other"),
        (277, "ADD_ABS_LO12_NC", "other"),
        # LDST 家族按 ABI(IHI0056)+binutils 编号：278/284/285/286 是 8/16/32/64 位，
        # 287 是 MOVW_PREL_G0。这里曾经整体下移一格（284=LDST8、287=LDST64），
        # 结果 284~287 四条重定位全部被叫成小一号的类型名。
        (278, "LDST8_ABS_LO12_NC", "other"),
        (282, "JUMP26", "other"),
        (283, "CALL26", "other"),
        (284, "LDST16_ABS_LO12_NC", "other"),
        (285, "LDST32_ABS_LO12_NC", "other"),
        (286, "LDST64_ABS_LO12_NC", "other"),
        (287, "MOVW_PREL_G0", "other"),
        (299, "LDST128_ABS_LO12_NC", "other"),
        (1024, "COPY", "copy"),
        (1025, "GLOB_DAT", "glob_dat"),
        (1026, "JUMP_SLOT", "jump_slot"),
        (1027, "RELATIVE", "relative"),
        (1028, "TLS_DTPMOD", "tls"),
        (1029, "TLS_DTPREL", "tls"),
        (1030, "TLS_TPREL", "tls"),
        (1031, "TLSDESC", "tls"),
        (1032, "IRELATIVE", "irelative"),
        # 1033 在 AArch64 ABI(IHI0056) 里没有定义，binutils 2.47 的 readelf 也报
        # "unrecognized"；原先写成 TLS_IRELATIVE 属于凭空造名，未知编号应回退成
        # R_AARCH64_1033 这种可辨认的编号形式。
    )),
    62: ("X86_64", _reloc_table(
        (0, "NONE", "none"),
        (1, "64", "absolute"),
        (2, "PC32", "other"),
        (3, "GOT32", "other"),
        (4, "PLT32", "other"),
        (5, "COPY", "copy"),
        (6, "GLOB_DAT", "glob_dat"),
        (7, "JUMP_SLOT", "jump_slot"),
        (8, "RELATIVE", "relative"),
        (9, "GOTPCREL", "other"),
        (10, "32", "absolute"),
        (11, "32S", "absolute"),
        (12, "16", "absolute"),
        (13, "PC16", "other"),
        (14, "8", "absolute"),
        (15, "PC8", "other"),
        (16, "DTPMOD64", "tls"),
        (17, "DTPOFF64", "tls"),
        (18, "TPOFF64", "tls"),
        (19, "TLSGD", "tls"),
        (20, "TLSLD", "tls"),
        (21, "DTPOFF32", "tls"),
        (22, "GOTTPOFF", "tls"),
        (23, "TPOFF32", "tls"),
        (24, "PC64", "other"),
        (25, "GOTOFF64", "other"),
        (26, "GOTPC32", "other"),
        (27, "GOT64", "other"),
        (28, "GOTPCREL64", "other"),
        (29, "GOTPC64", "other"),
        (30, "GOTPLT64", "other"),
        (31, "PLTOFF64", "other"),
        (32, "SIZE32", "other"),
        (33, "SIZE64", "other"),
        (34, "GOTPC32_TLSDESC", "tls"),
        (35, "TLSDESC_CALL", "tls"),
        (36, "TLSDESC", "tls"),
        (37, "IRELATIVE", "irelative"),
        (38, "RELATIVE64", "relative"),
        (41, "GOTPCRELX", "other"),
        (42, "REX_GOTPCRELX", "other"),
    )),
    40: ("ARM", _reloc_table(
        (0, "NONE", "none"),
        (1, "PC24", "other"),
        (2, "ABS32", "absolute"),
        (3, "REL32", "other"),
        (5, "ABS16", "absolute"),
        (6, "ABS12", "absolute"),
        (8, "ABS8", "absolute"),
        (10, "THM_CALL", "other"),
        (13, "TLS_DESC", "tls"),
        (17, "TLS_DTPMOD32", "tls"),
        (18, "TLS_DTPOFF32", "tls"),
        (19, "TLS_TPOFF32", "tls"),
        (20, "COPY", "copy"),
        (21, "GLOB_DAT", "glob_dat"),
        (22, "JUMP_SLOT", "jump_slot"),
        (23, "RELATIVE", "relative"),
        (24, "GOTOFF32", "other"),
        (25, "BASE_PREL", "other"),
        (26, "GOT_BREL", "other"),
        (27, "PLT32", "other"),
        (28, "CALL", "other"),
        (29, "JUMP24", "other"),
        (30, "THM_JUMP24", "other"),
        (160, "IRELATIVE", "irelative"),
    )),
    3: ("386", _reloc_table(
        (0, "NONE", "none"),
        (1, "32", "absolute"),
        (2, "PC32", "other"),
        (3, "GOT32", "other"),
        (4, "PLT32", "other"),
        (5, "COPY", "copy"),
        (6, "GLOB_DAT", "glob_dat"),
        (7, "JUMP_SLOT", "jump_slot"),
        (8, "RELATIVE", "relative"),
        (9, "GOTOFF", "other"),
        (10, "GOTPC", "other"),
        (14, "TLS_TPOFF", "tls"),
        # i386 的 TLS 家族按 SysV i386 psABI 编号：15=TLS_IE、16=TLS_GOTIE、17=TLS_LE、
        # 35=TLS_DTPMOD32、36=TLS_DTPOFF32、37=TLS_TPOFF32、41=TLS_DESC、42=IRELATIVE。
        # 这里曾经整体错位：15~17 被写成 DTPMOD32/DTPOFF32/TPOFF32、35 被写成 TLS_DESC，
        # 于是这四类重定位全部被叫成别的类型（readelf 对照会直接矛盾）。
        (15, "TLS_IE", "tls"),
        (16, "TLS_GOTIE", "tls"),
        (17, "TLS_LE", "tls"),
        (35, "TLS_DTPMOD32", "tls"),
        (36, "TLS_DTPOFF32", "tls"),
        (37, "TLS_TPOFF32", "tls"),
        (41, "TLS_DESC", "tls"),
        (42, "IRELATIVE", "irelative"),
    )),
    243: ("RISCV", _reloc_table(
        (0, "NONE", "none"),
        (1, "32", "absolute"),
        (2, "64", "absolute"),
        (3, "RELATIVE", "relative"),
        (4, "COPY", "copy"),
        (5, "JUMP_SLOT", "jump_slot"),
        (6, "TLS_DTPMOD32", "tls"),
        (7, "TLS_DTPMOD64", "tls"),
        (8, "TLS_DTPREL32", "tls"),
        (9, "TLS_DTPREL64", "tls"),
        (10, "TLS_TPREL32", "tls"),
        (11, "TLS_TPREL64", "tls"),
        (16, "BRANCH", "other"),
        (17, "JAL", "other"),
        (18, "CALL", "other"),
        (19, "CALL_PLT", "other"),
        # 23/24 是 PCREL_HI20/PCREL_LO12_I；ADD*/SUB* 家族从 33 起（ADD32=35、ADD64=36）。
        # 这里曾经把 ADD32/ADD64 写到 23/24，等于把最常见的一对 PC 相对重定位叫错名字。
        (23, "PCREL_HI20", "other"),
        (24, "PCREL_LO12_I", "other"),
        (25, "PCREL_LO12_S", "other"),
        (35, "ADD32", "other"),
        (36, "ADD64", "other"),
        (58, "IRELATIVE", "irelative"),
    )),
}
#: ``kind`` 参数可取的过滤值：语义分类（更常用）+ 结构类型（rela/rel/plt）
RELOC_KIND_FILTERS: dict[str, tuple[str, str]] = {
    "relative": ("type_class", "relative"),
    "glob_dat": ("type_class", "glob_dat"),
    "jump_slot": ("type_class", "jump_slot"),
    "irelative": ("type_class", "irelative"),
    "copy": ("type_class", "copy"),
    "absolute": ("type_class", "absolute"),
    "tls": ("type_class", "tls"),
    "none": ("type_class", "none"),
    "rela": ("kind", "rela"),
    "rel": ("kind", "rel"),
    "plt": ("kind", "plt"),
}
_RELOC_KIND_ALIASES = {
    "globdat": "glob_dat",
    "got": "glob_dat",
    "jumpslot": "jump_slot",
    "abs": "absolute",
}
#: 常见 section 名（识别用，不是白名单）
KNOWN_SECTIONS = (
    ".text", ".rodata", ".data", ".bss", ".init", ".fini", ".plt", ".got",
    ".dynsym", ".dynstr", ".symtab", ".strtab", ".dynamic", ".rela.dyn",
    ".rela.plt", ".rel.dyn", ".rel.plt", ".init_array", ".fini_array",
    ".hash", ".gnu.hash", ".eh_frame", ".comment", ".note",
)
#: 单文件上限（超过只读头部，避免把超大镜像整个读进内存）
MAX_PARSE_BYTES = 512 * 1024 * 1024
#: info() 里最多回显的 section 数
MAX_INFO_SECTIONS = 200


class ElfError(ValueError):
    """不是可解析的 ELF，或请求越界。"""


# ---------------------------------------------------------------------------
# 读取助手
# ---------------------------------------------------------------------------
def _load(source: str | Path | bytes | bytearray) -> tuple[bytes, str]:
    """取字节：支持路径（真读盘）或直接给 bytes（便于测试与内存处理）。"""
    if isinstance(source, (bytes, bytearray)):
        return bytes(source), "<memory>"
    path = Path(source)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ElfError(f"读不到文件：{exc}") from exc
    if size > MAX_PARSE_BYTES:
        raise ElfError(f"文件过大（{size} 字节 > 上限 {MAX_PARSE_BYTES}），拒绝整个读入")
    try:
        return path.read_bytes(), str(path)
    except OSError as exc:
        raise ElfError(f"读不到文件：{exc}") from exc


def _flags_text(flags: int, *, write: int, exec_: int, read: int) -> str:
    text = ""
    text += "R" if flags & read else "-"
    text += "W" if flags & write else "-"
    text += "X" if flags & exec_ else "-"
    return text


def _hex_preview(data: bytes, limit: int = 64) -> str:
    return " ".join(f"{byte:02x}" for byte in data[:limit]) + (" …" if len(data) > limit else "")


def _parse_hex_bytes(raw: Any) -> bytes:
    """把用户给的新字节解析成 bytes：支持 ``90000000`` / ``0x90 0x00`` / ``00 90`` / bytes。"""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    text = str(raw or "").strip()
    if not text:
        raise ElfError("缺少要写入的字节（hex_bytes）")
    cleaned = text.replace("0x", " ").replace("0X", " ").replace(",", " ")
    cleaned = "".join(cleaned.split())
    if not cleaned:
        raise ElfError("hex_bytes 里没有有效十六进制")
    if len(cleaned) % 2:
        raise ElfError(f"hex_bytes 长度为奇数（{len(cleaned)} 位），每字节需要 2 位十六进制")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ElfError(f"hex_bytes 不是合法十六进制：{exc}") from exc


# ---------------------------------------------------------------------------
# 重定位助手
# ---------------------------------------------------------------------------
#: struct 解包器缓存（key = (是否 64 位, 是否小端, 是否带 addend)）
_RELOC_STRUCTS: dict[tuple[bool, bool, bool], struct.Struct] = {}


def _reloc_struct(is64: bool, little: bool, has_addend: bool) -> struct.Struct:
    """按 ELF 位宽/端序取（或建）一个重定位条目解包器。"""
    key = (bool(is64), bool(little), bool(has_addend))
    cached = _RELOC_STRUCTS.get(key)
    if cached is not None:
        return cached
    prefix = "<" if little else ">"
    if is64:
        layout = "QQq" if has_addend else "QQ"
    else:
        layout = "IIi" if has_addend else "II"
    built = struct.Struct(prefix + layout)
    _RELOC_STRUCTS[key] = built
    return built


def _normalize_reloc_kind(kind: Any) -> tuple[str, str] | None:
    """把 ``kind`` 规范成 ``(字段, 取值)``；空值表示不过滤，未知取值抛 ElfError。"""
    text = str(kind or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not text:
        return None
    key = _RELOC_KIND_ALIASES.get(text, text)
    spec = RELOC_KIND_FILTERS.get(key)
    if spec is None:
        allowed = "、".join(sorted(RELOC_KIND_FILTERS))
        raise ElfError(f"kind 只能取 {allowed}（收到 {kind!r}）")
    return spec


def _reloc_matches(entry: dict[str, Any], spec: tuple[str, str]) -> bool:
    field, value = spec
    return entry.get(field) == value


def _reloc_entry_text(entry: dict[str, Any]) -> str:
    """把一条重定位压成一句人话（用于 note/hint）。"""
    symbol = entry.get("symbol") or "（无符号）"
    addend = entry.get("addend")
    text = f"{entry.get('type', '')} {symbol}"
    if addend is not None:
        text += f" + {addend:#x}" if addend >= 0 else f" - {-addend:#x}"
    return text


# ---------------------------------------------------------------------------
# ELF 对象
# ---------------------------------------------------------------------------
class Elf:
    """一个 ELF 文件的只读视图（头部/段表/节表立即解析，符号与 dynamic 惰性解析）。"""

    def __init__(self, source: str | Path | bytes | bytearray) -> None:
        self.data, self.label = _load(source)
        self._symbols_cache: list[dict[str, Any]] | None = None
        self._dynamic_cache: list[tuple[int, int]] | None = None
        self._dynamic_strings: dict[str, Any] | None = None
        # 重定位相关缓存（表区间只解析一次；条目按需流式扫，不整表缓存）
        self._reloc_regions_cache: list[dict[str, Any]] | None = None
        self._reloc_notes: list[str] = []
        self._dynamic_tags_cache: dict[int, int] | None = None
        self._reloc_symtab_ready = False
        self._reloc_symtab: dict[str, Any] | None = None
        self._reloc_symbol_cache: dict[int, dict[str, Any] | None] = {}
        self._alloc_sections_ready = False
        self._alloc_sections: list[dict[str, Any]] = []
        self._alloc_section_addrs: list[int] = []
        self._parse_header()
        self._parse_segments()
        self._parse_sections()

    # ---- 头部 ---------------------------------------------------------
    def _parse_header(self) -> None:
        data = self.data
        if len(data) < 52:
            raise ElfError(f"文件太短（{len(data)} 字节），不可能是 ELF")
        if data[:4] != ELF_MAGIC:
            raise ElfError("不是 ELF（magic 不是 \\x7fELF）")
        elf_class = data[4]
        elf_data = data[5]
        if elf_class not in (ELFCLASS32, ELFCLASS64):
            raise ElfError(f"未知 EI_CLASS={elf_class}（只支持 32/64 位）")
        if elf_data not in (ELFDATA2LSB, ELFDATA2MSB):
            raise ElfError(f"未知 EI_DATA={elf_data}（只支持小端/大端）")
        self.is64 = elf_class == ELFCLASS64
        self.little_endian = elf_data == ELFDATA2LSB
        self.endian = "little" if self.little_endian else "big"
        self.format = f"elf{64 if self.is64 else 32}-{'le' if self.little_endian else 'be'}"
        self.required_size = 64 if self.is64 else 52
        if len(data) < self.required_size:
            raise ElfError(f"ELF {self.format} 头部被截断（需要 {self.required_size} 字节）")

        read_u16 = self._u16
        read_u32 = self._u32
        read_u64 = self._u64
        self.e_type = read_u16(16)
        self.e_machine = read_u16(18)
        self.e_version = read_u32(20)
        if self.is64:
            self.entry = read_u64(24)
            self.phoff = read_u64(32)
            self.shoff = read_u64(40)
            self.flags = read_u32(48)
            self.ehsize = read_u16(52)
            self.phentsize = read_u16(54)
            self.phnum = read_u16(56)
            self.shentsize = read_u16(58)
            self.shnum = read_u16(60)
            self.shstrndx = read_u16(62)
        else:
            self.entry = read_u32(24)
            self.phoff = read_u32(28)
            self.shoff = read_u32(32)
            self.flags = read_u32(36)
            self.ehsize = read_u16(40)
            self.phentsize = read_u16(42)
            self.phnum = read_u16(44)
            self.shentsize = read_u16(46)
            self.shnum = read_u16(48)
            self.shstrndx = read_u16(50)
        self.machine = EM_NAMES.get(self.e_machine, f"em_{self.e_machine}")
        self.osabi = data[7]

    # ---- 基础读取（按 endianness）--------------------------------------
    def _u8(self, offset: int) -> int:
        self._check(offset, 1)
        return self.data[offset]

    def _u16(self, offset: int) -> int:
        self._check(offset, 2)
        return int.from_bytes(self.data[offset:offset + 2], self.endian)

    def _u32(self, offset: int) -> int:
        self._check(offset, 4)
        return int.from_bytes(self.data[offset:offset + 4], self.endian)

    def _u64(self, offset: int) -> int:
        self._check(offset, 8)
        return int.from_bytes(self.data[offset:offset + 8], self.endian)

    def _i32(self, offset: int) -> int:
        value = self._u32(offset)
        return value - (1 << 32) if value & 0x80000000 else value

    def _i64(self, offset: int) -> int:
        value = self._u64(offset)
        return value - (1 << 64) if value & 0x8000000000000000 else value

    def _check(self, offset: int, size: int) -> None:
        if offset < 0 or offset + size > len(self.data):
            raise ElfError(f"读取越界：偏移 {offset} + {size} > 文件大小 {len(self.data)}")

    def _cstr(self, offset: int) -> str:
        """读 NUL 结尾字符串（越界就截到文件尾，不抛）。"""
        if offset < 0 or offset >= len(self.data):
            return ""
        end = self.data.find(b"\x00", offset)
        if end < 0:
            end = len(self.data)
        return self.data[offset:end].decode("utf-8", "replace")

    # ---- program headers ----------------------------------------------
    def _parse_segments(self) -> None:
        self.segments: list[dict[str, Any]] = []
        if not self.phoff or not self.phnum:
            return
        expected = 56 if self.is64 else 32
        if self.phentsize and self.phentsize < expected:
            raise ElfError(f"phentsize={self.phentsize} 小于 {self.format} 的 {expected}")
        stride = self.phentsize or expected
        for index in range(self.phnum):
            base = self.phoff + index * stride
            if base + expected > len(self.data):
                raise ElfError(f"program header #{index} 越界（文件被截断？）")
            if self.is64:
                p_type = self._u32(base)
                p_flags = self._u32(base + 4)
                p_offset = self._u64(base + 8)
                p_vaddr = self._u64(base + 16)
                p_paddr = self._u64(base + 24)
                p_filesz = self._u64(base + 32)
                p_memsz = self._u64(base + 40)
                p_align = self._u64(base + 48)
            else:
                p_type = self._u32(base)
                p_offset = self._u32(base + 4)
                p_vaddr = self._u32(base + 8)
                p_paddr = self._u32(base + 12)
                p_filesz = self._u32(base + 16)
                p_memsz = self._u32(base + 20)
                p_flags = self._u32(base + 24)
                p_align = self._u32(base + 28)
            self.segments.append({
                "index": index,
                "type": PT_NAMES.get(p_type, f"0x{p_type:x}"),
                "type_raw": p_type,
                "flags": _flags_text(p_flags, write=PF_W, exec_=PF_X, read=PF_R),
                "flags_raw": p_flags,
                "offset": p_offset,
                "vaddr": p_vaddr,
                "paddr": p_paddr,
                "filesz": p_filesz,
                "memsz": p_memsz,
                "align": p_align,
                "bias": (p_vaddr - p_offset) if p_filesz else 0,
            })

    @property
    def load_segments(self) -> list[dict[str, Any]]:
        """PT_LOAD 段（VA↔offset 映射的唯一依据）。"""
        return [item for item in self.segments if item["type_raw"] == PT_LOAD]

    # ---- section headers ----------------------------------------------
    def _parse_sections(self) -> None:
        self.sections_list: list[dict[str, Any]] = []
        if not self.shoff or not self.shnum:
            return
        expected = 64 if self.is64 else 40
        if self.shentsize and self.shentsize < expected:
            raise ElfError(f"shentsize={self.shentsize} 小于 {self.format} 的 {expected}")
        stride = self.shentsize or expected
        raw_sections: list[dict[str, Any]] = []
        for index in range(self.shnum):
            base = self.shoff + index * stride
            if base + expected > len(self.data):
                raise ElfError(f"section header #{index} 越界（文件被截断？）")
            sh_name = self._u32(base)
            sh_type = self._u32(base + 4)
            if self.is64:
                sh_flags = self._u64(base + 8)
                sh_addr = self._u64(base + 16)
                sh_offset = self._u64(base + 24)
                sh_size = self._u64(base + 32)
                sh_link = self._u32(base + 40)
                sh_info = self._u32(base + 44)
                sh_addralign = self._u64(base + 48)
                sh_entsize = self._u64(base + 56)
            else:
                sh_flags = self._u32(base + 8)
                sh_addr = self._u32(base + 12)
                sh_offset = self._u32(base + 16)
                sh_size = self._u32(base + 20)
                sh_link = self._u32(base + 24)
                sh_info = self._u32(base + 28)
                sh_addralign = self._u32(base + 32)
                sh_entsize = self._u32(base + 36)
            raw_sections.append({
                "index": index,
                "name_offset": sh_name,
                "type_raw": sh_type,
                "flags_raw": sh_flags,
                "addr": sh_addr,
                "offset": sh_offset,
                "size": sh_size,
                "link": sh_link,
                "info": sh_info,
                "addralign": sh_addralign,
                "entsize": sh_entsize,
            })
        # 名称表
        names: bytes = b""
        if self.shstrndx < len(raw_sections):
            header = raw_sections[self.shstrndx]
            start = header["offset"]
            end = min(len(self.data), start + header["size"])
            if 0 <= start < len(self.data):
                names = self.data[start:end]
        for raw in raw_sections:
            name = ""
            position = raw["name_offset"]
            if names and position < len(names):
                stop = names.find(b"\x00", position)
                if stop < 0:
                    stop = len(names)
                name = names[position:stop].decode("utf-8", "replace")
            sh_type = raw["type_raw"]
            self.sections_list.append({
                "index": raw["index"],
                "name": name,
                "type": SHT_NAMES.get(sh_type, f"0x{sh_type:x}"),
                "type_raw": sh_type,
                "flags": _flags_text(raw["flags_raw"], write=SHF_WRITE, exec_=SHF_EXECINSTR, read=SHF_ALLOC),
                "flags_raw": raw["flags_raw"],
                "offset": raw["offset"],
                "size": raw["size"],
                "addr": raw["addr"],
                "link": raw["link"],
                "info": raw["info"],
                "entsize": raw["entsize"],
            })

    def section(self, name: str) -> dict[str, Any] | None:
        """按名字找 section（找不到返回 None）。"""
        for item in self.sections_list:
            if item["name"] == name:
                return item
        return None

    # ---- VA ↔ 文件偏移 -------------------------------------------------
    def va_to_offset(self, va: int) -> int | None:
        """虚拟地址 → 文件偏移；不在任何 PT_LOAD 的**文件区间**内则返回 None。"""
        value = int(va)
        for segment in self.load_segments:
            start = segment["vaddr"]
            # 只用 p_filesz：p_memsz 里超出 filesz 的部分是 .bss，文件里没有对应字节
            if start <= value < start + segment["filesz"]:
                return segment["offset"] + (value - start)
        return None

    def offset_to_va(self, offset: int) -> int | None:
        """文件偏移 → 虚拟地址；不在任何 PT_LOAD 内则返回 None。"""
        value = int(offset)
        for segment in self.load_segments:
            start = segment["offset"]
            if start <= value < start + segment["filesz"]:
                return segment["vaddr"] + (value - start)
        return None

    def segment_of_va(self, va: int) -> dict[str, Any] | None:
        value = int(va)
        for segment in self.load_segments:
            if segment["vaddr"] <= value < segment["vaddr"] + segment["filesz"]:
                return segment
        return None

    def segment_of_offset(self, offset: int) -> dict[str, Any] | None:
        value = int(offset)
        for segment in self.load_segments:
            if segment["offset"] <= value < segment["offset"] + segment["filesz"]:
                return segment
        return None

    def section_of_va(self, va: int) -> dict[str, Any] | None:
        """VA 落在哪个**已分配**节里；找不到返回 None。

        必须限定 SHF_ALLOC：非分配节（.comment / .symtab / .strtab / .shstrtab / .gnu_debuglink）
        的 sh_addr 在规范里没有运行时意义，真实 .so 普遍把它写成 0；不过滤的话，
        第一个 PT_LOAD 开头那段（ELF 头、程序头、.note 之前）会被错标成 ".comment" / ".symtab"，
        用户拿着这个节名去改字节就会改错地方。
        """
        value = int(va)
        for item in self.sections_list:
            if not item["size"] or not (item["flags_raw"] & SHF_ALLOC):
                continue
            if item["addr"] <= value < item["addr"] + item["size"]:
                return item
        return None

    def section_of_offset(self, offset: int) -> dict[str, Any] | None:
        value = int(offset)
        for item in self.sections_list:
            if item["type_raw"] == SHT_NOBITS or not item["size"]:
                continue
            if item["offset"] <= value < item["offset"] + item["size"]:
                return item
        return None

    # ---- 符号表 --------------------------------------------------------
    def _symbol_table(self, sh_type: int) -> list[dict[str, Any]]:
        """解析一个符号表 section（SHT_DYNSYM / SHT_SYMTAB）。"""
        result: list[dict[str, Any]] = []
        for header in self.sections_list:
            if header["type_raw"] != sh_type or not header["size"]:
                continue
            strings_start = 0
            if header["link"] < len(self.sections_list):
                strings_start = self.sections_list[header["link"]]["offset"]
            expected = 24 if self.is64 else 16
            stride = header["entsize"] or expected
            if stride < expected:
                continue
            count = header["size"] // stride
            base = header["offset"]
            for index in range(count):
                entry = base + index * stride
                if entry + expected > len(self.data):
                    break
                st_name = self._u32(entry)
                if self.is64:
                    st_info = self._u8(entry + 4)
                    st_other = self._u8(entry + 5)
                    st_shndx = self._u16(entry + 6)
                    st_value = self._u64(entry + 8)
                    st_size = self._u64(entry + 16)
                else:
                    st_value = self._u32(entry + 4)
                    st_size = self._u32(entry + 8)
                    st_info = self._u8(entry + 12)
                    st_other = self._u8(entry + 13)
                    st_shndx = self._u16(entry + 14)
                name = self._cstr(strings_start + st_name) if st_name else ""
                bind = st_info >> 4
                kind = st_info & 0xF
                result.append({
                    "index": index,
                    "name": name,
                    "value": st_value,
                    "size": st_size,
                    "bind": STB_NAMES.get(bind, str(bind)),
                    "type": STT_NAMES.get(kind, str(kind)),
                    "type_raw": kind,
                    "visibility": STV_NAMES.get(st_other & 0x3, str(st_other & 0x3)),
                    "shndx": st_shndx,
                    "table": "dynsym" if sh_type == SHT_DYNSYM else "symtab",
                })
        return result

    @property
    def symbols_list(self) -> list[dict[str, Any]]:
        """全部符号（dynsym + symtab，去重按 (表,下标)）。"""
        if self._symbols_cache is None:
            found = self._symbol_table(SHT_DYNSYM) + self._symbol_table(SHT_SYMTAB)
            self._symbols_cache = found
        return self._symbols_cache

    def find_symbol(self, name: str, *, exact: bool = True) -> dict[str, Any] | None:
        """按名字找符号；exact=False 时退化为子串匹配（优先完全相等）。"""
        needle = str(name or "").strip()
        if not needle:
            return None
        if exact:
            for symbol in self.symbols_list:
                if symbol["name"] == needle:
                    return symbol
            return None
        lowered = needle.lower()
        partial: dict[str, Any] | None = None
        for symbol in self.symbols_list:
            current = symbol["name"]
            if current == needle:
                return symbol
            if partial is None and lowered in current.lower():
                partial = symbol
        return partial

    def list_symbols(
        self,
        filter: str | None = None,
        kind: str | None = None,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """列符号：``filter`` 按名字子串，``kind`` 按 FUNC/OBJECT/…（大小写不敏感）。"""
        needle = str(filter or "").strip().lower()
        wanted = str(kind or "").strip().upper()
        out: list[dict[str, Any]] = []
        for symbol in self.symbols_list:
            if needle and needle not in symbol["name"].lower():
                continue
            if wanted and symbol["type"].upper() != wanted and str(symbol["type_raw"]) != wanted:
                continue
            out.append(symbol)
            if len(out) >= max(1, int(limit)):
                break
        return out

    # ---- .dynamic ------------------------------------------------------
    def _dynamic_entries(self) -> list[tuple[int, int]]:
        if self._dynamic_cache is not None:
            return self._dynamic_cache
        entries: list[tuple[int, int]] = []
        dynamic = None
        for header in self.sections_list:
            if header["type_raw"] == SHT_DYNAMIC and header["size"]:
                dynamic = header
                break
        if dynamic is not None:
            stride = 16 if self.is64 else 8
            count = dynamic["size"] // stride
            for index in range(count):
                base = dynamic["offset"] + index * stride
                if base + stride > len(self.data):
                    break
                tag = self._i64(base) if self.is64 else self._i32(base)
                value = self._u64(base + 8) if self.is64 else self._u32(base + 4)
                entries.append((tag, value))
        else:
            for segment in self.segments:
                if segment["type_raw"] != PT_DYNAMIC:
                    continue
                stride = 16 if self.is64 else 8
                count = segment["filesz"] // stride
                for index in range(count):
                    base = segment["offset"] + index * stride
                    if base + stride > len(self.data):
                        break
                    tag = self._i64(base) if self.is64 else self._i32(base)
                    value = self._u64(base + 8) if self.is64 else self._u32(base + 4)
                    entries.append((tag, value))
                break
        self._dynamic_cache = entries
        return entries

    def dynamic_info(self) -> dict[str, Any]:
        """DT_NEEDED / SONAME / RPATH / RUNPATH / FLAGS + 字符串表定位结果。"""
        if self._dynamic_strings is not None:
            return self._dynamic_strings
        entries = self._dynamic_entries()
        string_table_va = None
        string_table_size = 0
        for tag, value in entries:
            if tag == DT_STRTAB:
                string_table_va = value
            elif tag == DT_STRSZ:
                string_table_size = value
        string_base: int | None = None
        if string_table_va is not None:
            string_base = self.va_to_offset(string_table_va)
        needed: list[str] = []
        soname = ""
        rpath: list[str] = []
        runpath: list[str] = []
        flags = 0
        for tag, value in entries:
            if tag == DT_NULL:
                break
            if tag not in (DT_NEEDED, DT_SONAME, DT_RPATH, DT_RUNPATH, DT_FLAGS):
                continue
            if string_base is None:
                continue
            text = self._cstr(string_base + value) if value < (string_table_size or (1 << 62)) else ""
            if not text:
                continue
            if tag == DT_NEEDED:
                needed.append(text)
            elif tag == DT_SONAME:
                soname = text
            elif tag == DT_RPATH:
                rpath.extend(part for part in text.split(":") if part)
            elif tag == DT_RUNPATH:
                runpath.extend(part for part in text.split(":") if part)
            elif tag == DT_FLAGS:
                flags = value
        info = {
            "entries": len(entries),
            "soname": soname,
            "needed": needed,
            "rpath": rpath,
            "runpath": runpath,
            "flags": flags,
            "flags_text": [name for bit, name in sorted(DF_NAMES.items()) if flags & bit],
            "strtab_va": string_table_va,
            "strtab_offset": string_base,
            "strtab_size": string_table_size,
        }
        self._dynamic_strings = info
        return info

    # ---- 重定位 --------------------------------------------------------
    def _dynamic_tags(self) -> dict[int, int]:
        """把 .dynamic 收成 tag -> value（只留第一个，遇 DT_NULL 截断）。"""
        if self._dynamic_tags_cache is not None:
            return self._dynamic_tags_cache
        tags: dict[int, int] = {}
        for tag, value in self._dynamic_entries():
            if tag == DT_NULL:
                break
            tags.setdefault(tag, value)
        self._dynamic_tags_cache = tags
        return tags

    def relocation_regions(self) -> list[dict[str, Any]]:
        """重定位表的文件区间：section 表优先，缺失时用 .dynamic 的 DT_RELA/DT_REL/DT_JMPREL。

        返回每项含 ``kind``（rela/rel/plt）、``base``（rela/rel）、``file_offset``、``size``、
        ``entsize``、``count``、``section``、``source``（section/dynamic）。同一区间只登记一次。
        """
        if self._reloc_regions_cache is not None:
            return self._reloc_regions_cache
        notes: list[str] = []
        found: list[dict[str, Any]] = []
        seen: set[tuple[str, int, int]] = set()

        def add(offset: Any, size: Any, *, base: str, kind: str, entsize: Any,
                section: str, source: str, link: Any = 0, info: Any = 0) -> None:
            expected = (24 if self.is64 else 12) if base == "rela" else (16 if self.is64 else 8)
            try:
                start, length = int(offset), int(size)
            except (TypeError, ValueError):
                return
            if length <= 0 or start < 0:
                return
            key = (base, start, length)
            if key in seen:
                return
            seen.add(key)
            stride = int(entsize or expected)
            if stride < expected or stride % expected:
                notes.append(
                    f"{section or source} 的 entsize={entsize!r} 不是 {expected} 的整数倍，按 {expected} 处理"
                )
                stride = expected
            if start >= len(self.data):
                notes.append(
                    f"{section or source} 的区间起点 0x{start:x} 越过文件尾（0x{len(self.data):x}），跳过"
                )
                return
            available = len(self.data) - start
            usable = min(length, available)
            if usable < length:
                notes.append(
                    f"{section or source} 声明 {length} 字节但文件只剩 {available} 字节，按截断处理"
                )
            count = usable // stride
            if count <= 0:
                notes.append(f"{section or source} 的区间不足一个条目（{usable} < {stride} 字节），跳过")
                return
            found.append({
                "kind": kind,
                "base": base,
                "section": section,
                "source": source,
                "file_offset": start,
                "size": usable,
                "declared_size": length,
                "entsize": stride,
                "count": count,
                "link": int(link or 0),
                "info": int(info or 0),
            })

        if self.e_type == 1:
            notes.append(
                "ET_REL（.o 目标文件）的 r_offset 是节内偏移，本工具按 VA 处理；映射不到时 file_offset=None"
            )

        # 1) section 表：SHT_RELA(4) / SHT_REL(9)
        for header in self.sections_list:
            if header["type_raw"] not in (SHT_RELA, SHT_REL) or not header["size"]:
                continue
            base = "rela" if header["type_raw"] == SHT_RELA else "rel"
            name = header["name"]
            add(
                header["offset"], header["size"],
                base=base,
                kind="plt" if ".plt" in name else base,
                entsize=header["entsize"],
                section=name,
                source="section",
                link=header["link"],
                info=header["info"],
            )

        # 2) .dynamic：section 表被剥离时的唯一线索
        tags = self._dynamic_tags()
        for tag_va, tag_size, tag_ent, base in (
            (DT_RELA, DT_RELASZ, DT_RELAENT, "rela"),
            (DT_REL, DT_RELSZ, DT_RELENT, "rel"),
        ):
            address = tags.get(tag_va)
            length = tags.get(tag_size)
            if address is None or not length:
                continue
            offset = self.va_to_offset(address)
            if offset is None:
                notes.append(
                    f"{DT_NAMES.get(tag_va, tag_va)} 指向的 VA 0x{address:x} 不在任何 PT_LOAD 的文件区间内，跳过"
                )
                continue
            add(offset, length, base=base, kind=base, entsize=tags.get(tag_ent),
                section="", source="dynamic")

        jump = tags.get(DT_JMPREL)
        jump_size = tags.get(DT_PLTRELSZ)
        if jump is not None and jump_size:
            offset = self.va_to_offset(jump)
            if offset is None:
                notes.append(
                    f"DT_JMPREL 指向的 VA 0x{jump:x} 不在任何 PT_LOAD 的文件区间内，跳过"
                )
            else:
                plt_rel = tags.get(DT_PLTREL)
                if plt_rel == DT_RELA:
                    base = "rela"
                elif plt_rel == DT_REL:
                    base = "rel"
                else:
                    base = "rela" if self.is64 else "rel"
                    notes.append(
                        f"DT_PLTREL 取值 {plt_rel!r} 不认识，按 {base} 解析 .plt 重定位"
                    )
                add(offset, jump_size, base=base, kind="plt",
                    entsize=tags.get(DT_RELAENT if base == "rela" else DT_RELENT),
                    section="", source="dynamic")

        found.sort(key=lambda item: (item["file_offset"], item["kind"]))
        self._reloc_regions_cache = found
        self._reloc_notes = notes
        return found

    def _reloc_type_name(self, type_num: int) -> tuple[str, str]:
        """类型编号 → ``(名字, 语义分类)``；未收录的机器/编号回退 ``R_<machine>_<num>``。"""
        entry = RELOC_TYPES.get(self.e_machine)
        if entry is None:
            return f"R_{self.machine.upper()}_{type_num}", "unknown"
        prefix, table = entry
        hit = table.get(type_num)
        if hit is None:
            return f"R_{prefix}_{type_num}", "unknown"
        return f"R_{prefix}_{hit[0]}", hit[1]

    def _reloc_symtab_view(self) -> dict[str, Any] | None:
        """重定位要用的符号表视图：优先 .dynsym，剥离时用 DT_SYMTAB/DT_STRTAB/DT_SYMENT。"""
        if self._reloc_symtab_ready:
            return self._reloc_symtab
        self._reloc_symtab_ready = True
        default_ent = 24 if self.is64 else 16
        view: dict[str, Any] | None = None
        for header in self.sections_list:
            if header["type_raw"] != SHT_DYNSYM or not header["size"]:
                continue
            strings: int | None = None
            if 0 < header["link"] < len(self.sections_list):
                strings = self.sections_list[header["link"]]["offset"]
            if strings is None:
                # sh_link 失效时退回 .dynamic 的 DT_STRTAB（有些裁剪过的 .so 两者不一致）
                strtab_va = self._dynamic_tags().get(DT_STRTAB)
                if strtab_va is not None:
                    strings = self.va_to_offset(strtab_va)
            stride = header["entsize"] or default_ent
            view = {
                "offset": header["offset"],
                "entsize": stride if stride >= default_ent else default_ent,
                "count": header["size"] // max(stride, default_ent),
                "strings": strings,
                "table": "dynsym",
            }
            break
        if view is None:
            tags = self._dynamic_tags()
            address = tags.get(DT_SYMTAB)
            if address is not None:
                offset = self.va_to_offset(address)
                if offset is not None:
                    strings = None
                    strtab_va = tags.get(DT_STRTAB)
                    if strtab_va is not None:
                        strings = self.va_to_offset(strtab_va)
                    stride = tags.get(DT_SYMENT) or default_ent
                    view = {
                        "offset": offset,
                        "entsize": stride if stride >= default_ent else default_ent,
                        "count": None,
                        "strings": strings,
                        "table": "dynamic",
                    }
        self._reloc_symtab = view
        return view

    def _reloc_symbol(self, index: int) -> dict[str, Any] | None:
        """按符号下标取符号（带缓存；下标 0 / 越界 / 无符号表都返回 None）。"""
        key = int(index)
        if key <= 0:
            return None
        if key in self._reloc_symbol_cache:
            return self._reloc_symbol_cache[key]
        result: dict[str, Any] | None = None
        view = self._reloc_symtab_view()
        if view is not None and view["strings"] is not None:
            stride = view["entsize"]
            count = view["count"]
            if count is None or key < count:
                base = view["offset"] + key * stride
                expected = 24 if self.is64 else 16
                if base >= 0 and base + expected <= len(self.data):
                    st_name = self._u32(base)
                    if self.is64:
                        st_info = self._u8(base + 4)
                        st_shndx = self._u16(base + 6)
                        value = self._u64(base + 8)
                        size = self._u64(base + 16)
                    else:
                        value = self._u32(base + 4)
                        size = self._u32(base + 8)
                        st_info = self._u8(base + 12)
                        st_shndx = self._u16(base + 14)
                    name = self._cstr(view["strings"] + st_name) if st_name else ""
                    result = {
                        "index": key,
                        "name": name,
                        "value": value,
                        "size": size,
                        "bind": STB_NAMES.get(st_info >> 4, str(st_info >> 4)),
                        "type": STT_NAMES.get(st_info & 0xF, str(st_info & 0xF)),
                        "shndx": st_shndx,
                        "table": view["table"],
                    }
        self._reloc_symbol_cache[key] = result
        return result

    def _ensure_alloc_sections(self) -> None:
        """建一份按 sh_addr 排序的已分配 section 索引（VA→节名 用二分，避免逐条线性扫）。"""
        if self._alloc_sections_ready:
            return
        self._alloc_sections_ready = True
        items = [
            item for item in self.sections_list
            if item["size"] and item["addr"] and (item["flags_raw"] & SHF_ALLOC)
        ]
        items.sort(key=lambda item: item["addr"])
        self._alloc_sections = items
        self._alloc_section_addrs = [item["addr"] for item in items]

    def _section_name_of_va(self, va: int) -> str:
        """VA 落在哪个已分配 section 里（找不到返回空串）。"""
        self._ensure_alloc_sections()
        if not self._alloc_section_addrs:
            return ""
        index = bisect.bisect_right(self._alloc_section_addrs, int(va)) - 1
        if index < 0:
            return ""
        item = self._alloc_sections[index]
        if item["addr"] <= va < item["addr"] + item["size"]:
            return item["name"]
        return ""

    def _reloc_entries(self) -> Iterator[dict[str, Any]]:
        """流式产出全部重定位条目（不整表缓存，超大 .so 也只保留当前条目）。"""
        for region in self.relocation_regions():
            base = region["file_offset"]
            stride = region["entsize"]
            count = region["count"]
            has_addend = region["base"] == "rela"
            unpack = _reloc_struct(self.is64, self.little_endian, has_addend).unpack_from
            for index in range(count):
                position = base + index * stride
                try:
                    values = unpack(self.data, position)
                except struct.error:  # pragma: no cover - 区间已在登记时裁过
                    break
                if has_addend:
                    raw_offset, info, addend = values
                else:
                    raw_offset, info = values
                    addend = None
                if self.is64:
                    sym_index = info >> 32
                    type_num = info & 0xFFFFFFFF
                else:
                    sym_index = info >> 8
                    type_num = info & 0xFF
                symbol = self._reloc_symbol(sym_index)
                file_offset = self.va_to_offset(raw_offset)
                segment = self.segment_of_va(raw_offset)
                type_name, type_class = self._reloc_type_name(type_num)
                yield {
                    "offset_va": raw_offset,
                    "file_offset": file_offset,
                    "type": type_name,
                    "type_num": type_num,
                    "symbol": (symbol or {}).get("name", ""),
                    "addend": addend,
                    "section": self._section_name_of_va(raw_offset),
                    "kind": region["kind"],
                    "type_class": type_class,
                    "symbol_index": sym_index,
                    "symbol_value": (symbol or {}).get("value"),
                    "segment": (segment or {}).get("index"),
                    "reloc_section": region["section"],
                    "source": region["source"],
                }

    def relocations(self, *, kind: str | None = None, limit: int = 200) -> dict[str, Any]:
        """列重定位（``kind`` 过滤语义/结构类型，``limit<=0`` 表示不限）。"""
        spec = _normalize_reloc_kind(kind)
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = 200
        if cap < 0:
            cap = 0
        counts = {"rela": 0, "rel": 0, "plt": 0}
        total = 0
        matched = 0
        shown: list[dict[str, Any]] = []
        for entry in self._reloc_entries():
            total += 1
            counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
            if spec is not None and not _reloc_matches(entry, spec):
                continue
            matched += 1
            if cap and len(shown) >= cap:
                continue
            shown.append(entry)
        payload: dict[str, Any] = {
            "format": self.format,
            "machine": self.machine,
            "type": ET_NAMES.get(self.e_type, str(self.e_type)),
            "total": total,
            "matched": matched,
            "shown": len(shown),
            "limit": cap or None,
            "truncated": matched > len(shown),
            "kinds": counts,
            "relocations": shown,
            "regions": [dict(item) for item in self.relocation_regions()],
            "notes": list(self._reloc_notes),
        }
        if not total:
            payload["note"] = (
                "没有找到重定位表：section 表里没有 SHT_RELA/SHT_REL，"
                ".dynamic 里也没有 DT_RELA/DT_REL/DT_JMPREL"
            )
        elif payload["truncated"]:
            payload["note"] = f"共 {matched} 条匹配，只回显前 {len(shown)} 条；limit=0 表示不限"
        return payload

    def reloc_summary(self, *, top: int = 12) -> dict[str, Any]:
        """按类型/语义/目标节统计重定位，用于判断「有没有大量指针表 / 有没有 PLT」。

        ``dynamic_relative_count`` 优先取 ``DT_RELACOUNT``/``DT_RELCOUNT``；缺失时按解析到的
        RELATIVE 条数兜底，``dynamic_relative_count_source`` 标明是 ``tag`` 还是 ``computed``。
        """
        try:
            top_n = max(1, int(top))
        except (TypeError, ValueError):
            top_n = 12
        type_counts: dict[str, dict[str, Any]] = {}
        section_counts: dict[str, int] = {}
        class_counts: dict[str, int] = {}
        kinds = {"rela": 0, "rel": 0, "plt": 0}
        addend = {"zero": 0, "nonzero": 0, "none": 0}
        total = 0
        unmapped = 0
        with_symbol = 0
        for entry in self._reloc_entries():
            total += 1
            kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1
            bucket = type_counts.get(entry["type"])
            if bucket is None:
                bucket = {
                    "type": entry["type"],
                    "type_num": entry["type_num"],
                    "class": entry["type_class"],
                    "count": 0,
                }
                type_counts[entry["type"]] = bucket
            bucket["count"] += 1
            class_counts[entry["type_class"]] = class_counts.get(entry["type_class"], 0) + 1
            section_name = entry["section"] or "(未知)"
            section_counts[section_name] = section_counts.get(section_name, 0) + 1
            if entry["addend"] is None:
                addend["none"] += 1
            elif entry["addend"] == 0:
                addend["zero"] += 1
            else:
                addend["nonzero"] += 1
            if entry["symbol"]:
                with_symbol += 1
            if entry["file_offset"] is None:
                unmapped += 1

        ordered = sorted(type_counts.values(), key=lambda item: (-item["count"], item["type"]))
        top_types = ordered[:top_n]
        for item in top_types:
            item["percent"] = round(100.0 * item["count"] / total, 2) if total else 0.0
        by_section = [
            {"section": name, "count": count}
            for name, count in sorted(section_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ]
        by_class = [
            {"class": name, "count": count, "desc": RELOC_CLASS_NAMES.get(name, "")}
            for name, count in sorted(class_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ]

        hints: list[str] = []
        relative = sum(item["count"] for item in ordered if item["class"] == "relative")
        if total and relative:
            hints.append(
                f"RELATIVE 占 {round(100.0 * relative / total, 1)}%：有较多指针表，"
                "符合 C++/il2cpp 元数据或静态初始化数组的特征"
            )
        if kinds["plt"]:
            hints.append(
                "存在 PLT 重定位（JUMP_SLOT）：导入函数经 GOT 槽间接调用；"
                "lazy 还是立即绑定看 DT_FLAGS/DT_BIND_NOW"
            )
        if any(item["class"] == "irelative" for item in ordered):
            hints.append(
                "存在 IRELATIVE：槽位由加载时的 resolver 计算，指向的函数无法从表里直接读出"
            )
        if not total:
            hints.append(
                "没有重定位表：可能是很小的 .so、被裁剪/加固，或只有 .relr.dyn"
                "（压缩格式的 RELATIVE 表，本工具不解析）"
            )
        if unmapped:
            hints.append(
                f"{unmapped} 条重定位的 r_offset 换不到文件偏移"
                "（VA 不在 PT_LOAD 的文件区间内，常见于 .bss 槽位）"
            )

        payload: dict[str, Any] = {
            "format": self.format,
            "machine": self.machine,
            "type": ET_NAMES.get(self.e_type, str(self.e_type)),
            "total": total,
            "by_type": top_types,
            "type_count": len(ordered),
            "types_truncated": len(ordered) > len(top_types),
            "by_class": by_class,
            "by_section": by_section,
            "kinds": kinds,
            "has_plt": kinds.get("plt", 0) > 0,
            "plt_total": kinds.get("plt", 0),
            "unmapped": unmapped,
            "with_symbol": with_symbol,
            "addend": addend,
            "regions": [dict(item) for item in self.relocation_regions()],
            "hints": hints,
            "notes": list(self._reloc_notes),
        }
        tags = self._dynamic_tags()
        tag_count = tags.get(DT_RELACOUNT, tags.get(DT_RELCOUNT))
        # DT_RELACOUNT/DT_RELCOUNT 缺失时，用刚统计到的 RELATIVE 条数兜底（source 标明来源）
        payload["dynamic_relative_count"] = tag_count if tag_count is not None else relative
        payload["dynamic_relative_count_source"] = "tag" if tag_count is not None else "computed"
        if not total:
            payload["note"] = "没有解析到重定位条目（详见 hints/notes）"
        return payload

    def _reloc_slot(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """读重定位槽位在**文件里**的当前字节（不是运行时值）。"""
        offset = entry["file_offset"]
        if offset is None:
            return None
        width = 8 if self.is64 else 4
        if offset < 0 or offset + width > len(self.data):
            return None
        raw = int.from_bytes(self.data[offset:offset + width], self.endian, signed=False)
        return {
            "file_offset": offset,
            "width": width,
            "value": raw,
            "hex": self.data[offset:offset + width].hex(),
            "va": self.offset_to_va(offset),
        }

    def reloc_at(self, va: Any) -> dict[str, Any]:
        """查某个 VA 上有没有重定位（也接受符号名）；没有就返回 reloc=None + note。"""
        target: int
        note = ""
        raw_text = str(va).strip()
        try:
            target = int(raw_text, 0)
        except (TypeError, ValueError):
            symbol = self.find_symbol(raw_text, exact=False) if raw_text else None
            if symbol is None or not symbol["value"]:
                raise ElfError(
                    f"va 既不是数字，也不是符号表里有地址的符号名：{va!r}"
                    "（可用 resolve/symbols 先查）"
                )
            target = int(symbol["value"])
            note = f"按符号 {symbol['name']} 的地址 0x{target:x} 查询"
        hit: dict[str, Any] | None = None
        near: dict[str, Any] | None = None
        for entry in self._reloc_entries():
            distance = abs(entry["offset_va"] - target)
            if distance == 0:
                hit = entry
                break
            if distance <= 0x40 and (
                near is None or distance < abs(near["offset_va"] - target)
            ):
                near = entry
        payload: dict[str, Any] = {"va": target, "reloc": hit, "near": near}
        if hit is not None:
            payload["slot"] = self._reloc_slot(hit)
            detail = _reloc_entry_text(hit)
            payload["note"] = f"{note}；{detail}" if note else detail
        elif near is not None:
            delta = near["offset_va"] - target
            detail = (
                f"该 VA 上没有重定位；最近的槽位在 0x{near['offset_va']:x}"
                f"（相距 {delta:+#x}，{_reloc_entry_text(near)}）"
            )
            payload["note"] = f"{note}；{detail}" if note else detail
        else:
            detail = "该 VA 上没有重定位，附近（±0x40）也没有重定位槽位"
            payload["note"] = f"{note}；{detail}" if note else detail
        return payload

    def reloc_targets(self, symbol: str, *, limit: int = 100) -> dict[str, Any]:
        """某符号被哪些地址重定位引用（GLOB_DAT/JUMP_SLOT 的落点 + 其他类型）。"""
        name = str(symbol or "").strip()
        if not name:
            raise ElfError("缺少符号名（symbol）")
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = 100
        if cap < 0:
            cap = 0
        references: list[dict[str, Any]] = []
        matched = 0
        kinds = {"rela": 0, "rel": 0, "plt": 0}
        for entry in self._reloc_entries():
            if entry["symbol_index"] == 0 or entry["symbol"] != name:
                continue
            matched += 1
            kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1
            if cap and len(references) >= cap:
                continue
            references.append(entry)
        references.sort(key=lambda item: item["offset_va"])
        info = self.find_symbol(name, exact=True)
        if not matched and info is None:
            raise ElfError(
                f"找不到符号：{name}（重定位表里没有引用它，符号表里也没有；"
                "可用 symbols() 先查，注意 C++ 名字是 mangled）"
            )
        payload: dict[str, Any] = {
            "symbol": name,
            "count": matched,
            "shown": len(references),
            "limit": cap or None,
            "truncated": matched > len(references),
            "kinds": kinds,
            "references": references,
            # 轻量别名：接线层/外部调用常用 targets，只留定位必要字段（避免整份 payload 翻倍）
            "targets": [
                {
                    "offset_va": item["offset_va"],
                    "file_offset": item["file_offset"],
                    "type": item["type"],
                    "type_num": item["type_num"],
                    "addend": item["addend"],
                    "section": item["section"],
                    "kind": item["kind"],
                }
                for item in references
            ],
            "notes": list(self._reloc_notes),
        }
        if info is not None:
            payload["symbol_info"] = info
            payload["undefined"] = bool(not info["value"] and info["shndx"] == 0)
        else:
            payload["undefined"] = None
        if not matched:
            payload["note"] = (
                f"符号 {name} 在符号表里存在，但没有任何重定位引用它"
                "（可能只在静态链接期使用，或名字不完全一致）"
            )
        elif kinds["plt"]:
            payload["note"] = (
                "JUMP_SLOT 落在 GOT/PLT 槽：文件里通常写 0，运行时由动态链接器填真实地址"
                "（本工具不解析运行时值）"
            )
        return payload

    # ---- 函数体 --------------------------------------------------------
    def function_bytes(self, name: str) -> dict[str, Any]:
        """按符号取函数体：文件偏移 + 长度 + 原始字节（**不反汇编**）。"""
        symbol = self.find_symbol(name, exact=False)
        if symbol is None:
            raise ElfError(f"找不到符号：{name}（用 symbols() 先查名字，注意 C++ 是 mangled）")
        return self.function_of_symbol(symbol)

    def function_of_symbol(self, symbol: dict[str, Any]) -> dict[str, Any]:
        if symbol["type"] != "FUNC":
            raise ElfError(
                f"符号 {symbol['name']} 不是函数（type={symbol['type']}）"
            )
        if not symbol["value"]:
            raise ElfError(f"符号 {symbol['name']} 没有地址（value=0，可能是未定义外部符号）")
        offset = self.va_to_offset(symbol["value"])
        if offset is None:
            raise ElfError(
                f"符号 {symbol['name']} 的地址 0x{symbol['value']:x} 不在任何 PT_LOAD 的文件区间内"
            )
        size = int(symbol["size"])
        available = len(self.data) - offset
        if size == 0:
            note = "符号 size=0（常见于汇编函数或裁剪过的 .dynsym），只给到下一个可能的边界前的字节"
            end = min(len(self.data), offset + 64)
        else:
            end = min(len(self.data), offset + size)
            note = ""
        payload = self.data[offset:end]
        return {
            "name": symbol["name"],
            "va": symbol["value"],
            "file_offset": offset,
            "size_declared": size,
            "size_available": len(payload),
            "available_bytes": available,
            "section": (self.section_of_offset(offset) or {}).get("name", ""),
            "segment_index": (self.segment_of_offset(offset) or {}).get("index"),
            "hex": payload.hex(),
            "hex_preview": _hex_preview(payload, 64),
            "note": note,
        }

    # ---- patch ---------------------------------------------------------
    def patch_bytes(self, offset: int, new_bytes: bytes) -> dict[str, Any]:
        """在给定文件偏移处替换字节（**不落盘**，只返回差异）。"""
        start = int(offset)
        end = start + len(new_bytes)
        if start < 0:
            raise ElfError("目标偏移不能为负")
        if end > len(self.data):
            raise ElfError(
                f"越界：目标区间 [{start:#x}, {end:#x}) 超出文件大小 {len(self.data):#x}"
            )
        segment = self.segment_of_offset(start)
        if segment is None:
            raise ElfError(f"目标偏移 {start:#x} 不在任何 PT_LOAD 段内，拒绝改写")
        if segment["offset"] + segment["filesz"] < end:
            raise ElfError("目标区间跨越了 PT_LOAD 的文件边界，拒绝改写")
        if not (segment["flags_raw"] & (PF_W | PF_X)):
            raise ElfError(
                f"目标段 [{segment['flags']}] 既不可写也不可执行（纯 R），拒绝 patch"
            )
        section = self.section_of_offset(start)
        old = self.data[start:end]
        return {
            "file_offset": start,
            "va": self.offset_to_va(start),
            "size": len(new_bytes),
            "old_hex": old.hex(),
            "new_hex": new_bytes.hex(),
            "old_preview": _hex_preview(old),
            "new_preview": _hex_preview(new_bytes),
            "identical": old == new_bytes,
            "section": (section or {}).get("name", ""),
            "segment_index": segment["index"],
            "segment_flags": segment["flags"],
        }


# ---------------------------------------------------------------------------
# 目标解析（"va:0x..." / "off:0x..." / 符号名 / 裸 0x 数字）
# ---------------------------------------------------------------------------
def _parse_target(elf: Elf, target: Any) -> tuple[int, str, dict[str, Any]]:
    """把 patch 的 target 解析成 (文件偏移, 说明, 附带信息)。"""
    text = str(target or "").strip()
    if not text:
        raise ElfError('缺少 target：写 "va:0x1234"、"off:0x1234" 或符号名')
    lowered = text.lower()
    if lowered.startswith("va:"):
        raw = text[3:].strip()
        try:
            va = int(raw, 0)
        except ValueError as exc:
            raise ElfError(f"va 不是合法数字：{raw!r}") from exc
        offset = elf.va_to_offset(va)
        if offset is None:
            raise ElfError(
                f"VA 0x{va:x} 不在任何 PT_LOAD 的文件区间内（是不是传了文件偏移？试试 off:0x{va:x}）"
            )
        return offset, f"va 0x{va:x}", {"va": va}
    if lowered.startswith(("off:", "offset:", "file:")):
        raw = text.split(":", 1)[1].strip()
        try:
            offset = int(raw, 0)
        except ValueError as exc:
            raise ElfError(f"offset 不是合法数字：{raw!r}") from exc
        return offset, f"offset 0x{offset:x}", {"offset": offset}
    if re_match_symbol(text):
        symbol = elf.find_symbol(text, exact=False)
        if symbol is None:
            raise ElfError(f"找不到符号：{text}（用 symbols(filter=...) 先查）")
        if not symbol["value"]:
            raise ElfError(f"符号 {text} 没有地址（未定义外部符号），无法定位")
        offset = elf.va_to_offset(symbol["value"])
        if offset is None:
            raise ElfError(f"符号 {text} 的地址 0x{symbol['value']:x} 不在文件区间内")
        return offset, f"symbol {symbol['name']}", {"symbol": symbol["name"], "va": symbol["value"]}
    try:
        value = int(text, 0)
    except ValueError as exc:
        raise ElfError(
            f'target 无法识别：{text!r}；用 "va:0x…"、"off:0x…" 或符号名'
        ) from exc
    offset = elf.va_to_offset(value)
    if offset is not None:
        return offset, f"va 0x{value:x}（裸数字按 VA 解释）", {"va": value}
    raise ElfError(
        f"裸数字 0x{value:x} 不在任何 PT_LOAD 的文件区间内；"
        f'如果要按文件偏移改，请写 "off:0x{value:x}"'
    )


def re_match_symbol(text: str) -> bool:
    """粗判是不是符号名（不是数字/前缀写法）。"""
    candidate = str(text or "").strip()
    if not candidate:
        return False
    lowered = candidate.lower()
    if lowered.startswith(("va:", "off:", "offset:", "file:", "0x")):
        return False
    try:
        int(candidate, 0)
    except ValueError:
        return True
    return False


# ---------------------------------------------------------------------------
# 公开 API（失败一律返回 {"ok": False, "error": ...}，不抛异常）
# ---------------------------------------------------------------------------
def _fail(message: str, **extra: Any) -> dict[str, Any]:
    payload = {"ok": False, "error": message}
    payload.update(extra)
    return payload


def info(source: str | Path | bytes | bytearray) -> dict[str, Any]:
    """ELF 概况：格式/机器/入口/段表/节表/soname/DT_NEEDED/计数。"""
    try:
        elf = Elf(source)
        dynamic = elf.dynamic_info()
        shown = elf.sections_list[:MAX_INFO_SECTIONS]
        return {
            "ok": True,
            "path": elf.label,
            "bytes": len(elf.data),
            "sha256": hashlib.sha256(elf.data).hexdigest()[:32],
            "format": elf.format,
            "class": 64 if elf.is64 else 32,
            "endian": elf.endian,
            "machine": elf.machine,
            "machine_raw": elf.e_machine,
            "type": ET_NAMES.get(elf.e_type, str(elf.e_type)),
            "type_raw": elf.e_type,
            "osabi": elf.osabi,
            "entry": elf.entry,
            "flags": elf.flags,
            "has_symtab": any(item["type_raw"] == SHT_SYMTAB for item in elf.sections_list),
            "soname": dynamic["soname"],
            "needed": dynamic["needed"],
            "rpath": dynamic["rpath"],
            "runpath": dynamic["runpath"],
            "flags_text": dynamic["flags_text"],
            "segments": elf.segments,
            "sections": shown,
            "sections_truncated": len(elf.sections_list) > len(shown),
            "known_sections": [item["name"] for item in elf.sections_list if item["name"] in KNOWN_SECTIONS],
            "counts": {
                "segments": len(elf.segments),
                "load_segments": len(elf.load_segments),
                "sections": len(elf.sections_list),
                "symbols": len(elf.symbols_list),
                "dynamic": dynamic["entries"],
            },
        }
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:  # 兜住极端输入
        return _fail(f"解析失败：{exc}")


def sections(
    source: str | Path | bytes | bytearray,
    filter: str | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """列节表（``filter`` 按名字子串）；失败返回 ``{"ok": False, "error": ...}``。"""
    try:
        elf = Elf(source)
        needle = str(filter or "").strip().lower()
        return [
            item for item in elf.sections_list
            if not needle or needle in item["name"].lower()
        ]
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"解析失败：{exc}")


def symbols(
    source: str | Path | bytes | bytearray,
    filter: str | None = None,
    kind: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]] | dict[str, Any]:
    """列符号（``filter`` 名字子串、``kind`` FUNC/OBJECT/…）；失败返回 ok=False。"""
    try:
        return Elf(source).list_symbols(filter, kind, limit=limit)
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"解析失败：{exc}")


def find_symbol(
    source: str | Path | bytes | bytearray,
    name: str,
    *,
    exact: bool = True,
) -> dict[str, Any]:
    """按名字找符号；找到返回 ``{"ok": True, "symbol": {...}}``。"""
    try:
        elf = Elf(source)
        symbol = elf.find_symbol(name, exact=exact)
        if symbol is None:
            hint = "（exact=false 可做子串匹配；C++ 名字是 mangled，可用符号片段搜）"
            return _fail(f"找不到符号：{name}{hint}")
        return {"ok": True, "symbol": symbol}
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"解析失败：{exc}")


def list_symbols(
    source: str | Path | bytes | bytearray,
    filter: str | None = None,
    kind: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]] | dict[str, Any]:
    """``symbols`` 的别名（与 Elf.list_symbols 同名，便于直接调用）。"""
    return symbols(source, filter, kind, limit=limit)


def resolve(
    source: str | Path | bytes | bytearray,
    addr: Any,
    mode: str = "va",
) -> dict[str, Any]:
    """地址换算：``mode="va"`` 把 VA 换成文件偏移，``mode="offset"`` 反之。

    返回里带所在段/节与 ``bias = p_vaddr - p_offset``——这就是「别再加硬编码 0x4000」的那个值。
    """
    try:
        elf = Elf(source)
        text = str(addr).strip()
        try:
            value = int(text, 0)
        except ValueError:
            symbol = elf.find_symbol(text, exact=False)
            if symbol is None:
                return _fail(
                    f"addr 既不是数字也不是符号名：{addr!r}（找不到符号；可用 symbols() 先查）"
                )
            if not symbol["value"]:
                return _fail(f"符号 {symbol['name']} 没有地址（未定义外部符号）")
            value = symbol["value"]
            text = f"symbol {symbol['name']}"
        direction = str(mode or "va").strip().lower()
        if direction in ("va", "vaddr", "virtual"):
            offset = elf.va_to_offset(value)
            if offset is None:
                return _fail(
                    f"VA 0x{value:x} 不在任何 PT_LOAD 的文件区间内"
                    f"（可加载段：{[hex(s['vaddr']) for s in elf.load_segments][:6]}）"
                )
            segment = elf.segment_of_va(value) or {}
            section = elf.section_of_va(value) or {}
            return {
                "ok": True,
                "input": text,
                "mode": "va",
                "va": value,
                "offset": offset,
                "bias": segment.get("bias", 0),
                "segment_index": segment.get("index"),
                "segment_flags": segment.get("flags", ""),
                "section": section.get("name", ""),
                "note": "bias = p_vaddr - p_offset；同段内可直接 offset = va - bias",
            }
        if direction in ("offset", "off", "file"):
            va = elf.offset_to_va(value)
            if va is None:
                return _fail(f"文件偏移 0x{value:x} 不在任何 PT_LOAD 的文件区间内")
            segment = elf.segment_of_offset(value) or {}
            section = elf.section_of_offset(value) or {}
            return {
                "ok": True,
                "input": text,
                "mode": "offset",
                "offset": value,
                "va": va,
                "bias": segment.get("bias", 0),
                "segment_index": segment.get("index"),
                "segment_flags": segment.get("flags", ""),
                "section": section.get("name", ""),
                "note": "bias = p_vaddr - p_offset；同段内可直接 va = offset + bias",
            }
        return _fail(f'mode 只能是 "va" 或 "offset"（收到 {mode!r}）')
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"换算失败：{exc}")


def read_func(source: str | Path | bytes | bytearray, name: str) -> dict[str, Any]:
    """取函数体字节区间（文件偏移 + 长度 + 前 64 字节预览）；**不反汇编**。"""
    try:
        elf = Elf(source)
        payload = elf.function_bytes(name)
        return {"ok": True, **payload}
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"读取失败：{exc}")


def patch(
    source: str | Path,
    target: Any,
    hex_bytes: Any,
    dry_run: bool = True,
) -> dict[str, Any]:
    """在 ``target``（``va:0x…`` / ``off:0x…`` / 符号名）处改字节。

    默认 ``dry_run=True``：只返回「原来是什么 / 将来是什么」，**不落盘**。
    ``dry_run=False`` 才会写文件；写入区间必须完整落在可写或可执行的 PT_LOAD 内。
    """
    try:
        elf = Elf(source)
        new_bytes = _parse_hex_bytes(hex_bytes)
        offset, described, extra = _parse_target(elf, target)
        result = elf.patch_bytes(offset, new_bytes)
        payload = {
            "ok": True,
            "path": elf.label,
            "target": described,
            "dry_run": bool(dry_run),
            **extra,
            **result,
        }
        if dry_run:
            payload["note"] = "dry_run：未写入任何字节；确认无误后用 dry_run=false 落盘"
            return payload
        data = bytearray(elf.data)
        data[result["file_offset"]:result["file_offset"] + result["size"]] = new_bytes
        try:
            Path(source).write_bytes(bytes(data))
        except OSError as exc:
            return _fail(f"写盘失败：{exc}", **payload)
        payload["written"] = True
        payload["sha256_after"] = hashlib.sha256(bytes(data)).hexdigest()[:32]
        payload["note"] = "已写入文件（建议先备份；改完记得重新签名 APK）"
        return payload
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"patch 失败：{exc}")


def relocations(
    source: str | Path | bytes | bytearray,
    *,
    kind: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """列重定位表条目（``kind`` 过滤，``limit<=0`` 表示不限）。

    每条含 ``offset_va``（r_offset，ET_DYN/ET_EXEC 下是 VA）、``file_offset``（换不到为 None）、
    ``type``/``type_num``、``symbol``、``addend``（SHT_REL 为 None）、``section``（槽位所在节）、
    ``kind``（rela/rel/plt）；另带 ``type_class``、``symbol_index``、``segment`` 等辅助字段。

    ``kind`` 可过滤语义分类：``relative`` / ``jump_slot`` / ``glob_dat`` / ``irelative`` /
    ``copy`` / ``absolute`` / ``tls`` / ``none``，也可过滤结构类型 ``rela`` / ``rel`` / ``plt``。
    """
    try:
        elf = Elf(source)
        payload = elf.relocations(kind=kind, limit=limit)
        return {"ok": True, "path": elf.label, **payload}
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"解析重定位失败：{exc}")


def reloc_summary(
    source: str | Path | bytes | bytearray,
    *,
    top: int = 12,
) -> dict[str, Any]:
    """重定位概况：总数、类型分布（top）、语义分布、目标节分布、有无 PLT。

    用于「这个 .so 有没有被加固 / 有没有大量 RELATIVE 指针表」这类判断。
    """
    try:
        elf = Elf(source)
        payload = elf.reloc_summary(top=top)
        return {"ok": True, "path": elf.label, **payload}
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"统计重定位失败：{exc}")


def reloc_at(
    source: str | Path | bytes | bytearray,
    va: Any,
) -> dict[str, Any]:
    """查某个 VA 上有没有重定位；也接受符号名（按其 st_value 查）。

    命中返回 ``{"ok": True, "reloc": {...}, "slot": {...}}``；没命中返回
    ``{"ok": True, "reloc": None, "near": ..., "note": ...}``。
    """
    try:
        elf = Elf(source)
        payload = elf.reloc_at(va)
        return {"ok": True, "path": elf.label, **payload}
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"查询重定位失败：{exc}")


def reloc_targets(
    source: str | Path | bytes | bytearray,
    symbol: str,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """某符号在哪些地址上被重定位引用（GLOB_DAT/JUMP_SLOT 的落点等）。"""
    try:
        elf = Elf(source)
        payload = elf.reloc_targets(symbol, limit=limit)
        return {"ok": True, "path": elf.label, **payload}
    except ElfError as exc:
        return _fail(str(exc))
    except (OSError, ValueError) as exc:
        return _fail(f"查询重定位引用失败：{exc}")


def describe() -> dict[str, Any]:
    """能力与诚实边界（供 capabilities()/dah_help 汇总）。"""
    return {
        "functions": [
            "info", "sections", "symbols", "find_symbol", "resolve", "read_func", "patch",
            "relocations", "reloc_summary", "reloc_at", "reloc_targets",
        ],
        "supports": [
            "ELF32/ELF64、小端/大端",
            "机器类型：aarch64/arm/i386/x86_64/mips/riscv 等（按 e_machine 报名字）",
            "PT_LOAD 段表的 VA↔文件偏移双向映射（带 bias = p_vaddr - p_offset）",
            "section 表、.dynsym/.symtab 符号、.dynamic 的 DT_NEEDED/SONAME/RPATH/RUNPATH/FLAGS",
            "函数体字节区间（偏移+长度+hex），patch 默认 dry_run",
            "重定位表 SHT_RELA(4)/SHT_REL(9)；section 表剥离时用 "
            "DT_RELA/DT_RELASZ/DT_RELAENT、DT_REL/DT_RELSZ/DT_RELENT、"
            "DT_JMPREL/DT_PLTRELSZ/DT_PLTREL 定位",
            "重定位类型命名：aarch64/x86_64/arm/i386/riscv 常见类型，其余回退 R_<machine>_<num>",
            "重定位目标 VA→文件偏移（换不到时 segment=None 但仍列出）、按符号聚合同一导入的落点",
        ],
        "limits": [
            "不反汇编、不还原指令语义，也不判断某地址是不是函数入口",
            "不做 C++ demangle（mangled 名字原样返回）",
            "不解析 .gnu.version*/.relr.dyn/DWARF 调试信息",
            "不支持 e_phnum 扩展（PN_XNUM）的内核 ELF",
            "patch 只允许落在可写或可执行的 PT_LOAD 内，且不校验改完是否能正常运行",
            "重定位只解析链接期静态表：不模拟动态链接器，不做 lazy PLT 运行时解析，"
            "也不读运行时 GOT 值（槽位给的是文件里的字节）",
            "只认 aarch64/x86_64/arm/i386/riscv 的类型名；其他机器回退 R_<machine>_<num>",
            "不做符号版本（.gnu.version*）匹配，同名不同版本无法区分",
            "不解析 .relr.dyn（压缩的 RELATIVE 表）；只有 .relr.dyn 的加固 .so 查不到重定位",
            "不解析 Android packed relocations（DT_ANDROID_REL/DT_ANDROID_RELA，APS2 压缩格式）",
            "ET_REL（.o 目标文件）的 r_offset 是节内偏移，不做该映射（file_offset 可能为 None）",
            "重定位条目按需流式扫描、不整表缓存：同一文件上反复调用会重复解析（大 .so 上偏慢）",
            "不校验重定位表与 GOT/PLT 实际布局的一致性，addend 只按表里的原值给出",
        ],
    }
