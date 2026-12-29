#!/usr/bin/env python
"""bench_elf_pyelftools.py —— 用 pyelftools 0.33 作独立仲裁器，交叉验证 DAH 的 ELF 解析。

设计原则
--------
1. **oracle 侧完全独立**：所有期望值都由 pyelftools 自己读出来（节表/段表/符号/重定位），
   再用本脚本里重新实现的「按 PT_LOAD 的 filesz 做 VA↔偏移映射」算期望值，
   不复用 DAH 的任何映射结果，避免「两边同一个错误互相印证」。
2. **走公开入口**：优先调用 dah_elf.info/sections/symbols/resolve/read_func/relocations/
   reloc_at/reloc_targets（这些正是 toolgroup 里 elf-* 子命令调用的函数）。
   为了不把 65MB 文件反复读 200 次，脚本把文件读成 bytes 只读一次，再传给公开 API
   （elf._load 对 bytes 是零拷贝）；另外仍用真实路径跑若干次，验证「路径/butes 两条入口等价」。
3. **全量 + 抽样双轨**：能在 1~2 秒内全量比对的（节、段、符号、重定位类型分布）就全量比；
   需要逐条构造 payload 的（elf-reloc 列表、reloc-at、reloc-sym、elf-func）按题面要求抽样，
   大文件额外给「前 N 条 + 随机 N 条」两个子集，并在输出里标明每个数字的来源。

用法
----
    set PYTHONPATH=<repo-root>\\data\\tools\\oracle\\pylibs
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_elf_pyelftools.py
    ... --quick            # 只跑小 .so
    ... --files a.so b.so  # 指定文件
    ... --only 4,6         # 只跑第 4/6 项检查
"""

from __future__ import annotations

import argparse
import collections
import random
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

HARNESS = Path(r"<repo-root>")
if str(HARNESS) not in sys.path:
    sys.path.insert(0, str(HARNESS))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

from elftools.elf.elffile import ELFFile  # 仲裁器
from elftools.elf import enums as _pt_enums

from dah.apk import elf as dah_elf

# ---------------------------------------------------------------------------
# pyelftools 枚举表（注意：elftools 的表是「名字 → 数值」，
# 且 ENUM_SH_TYPE_BASE 里 GNU 扩展项的值是十六进制**字符串**而非 int）
# ---------------------------------------------------------------------------
def _as_int(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value, 0)
        except ValueError:
            try:
                return int(value, 16)
            except ValueError:
                return None
    return None


def _clean(table: Any) -> dict[str, int]:
    if not isinstance(table, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in table.items():
        if str(key).startswith("_"):  # construct 的 _default_ 哨兵
            continue
        number = _as_int(value)
        if number is not None:
            out[str(key)] = number
    return out


E_MACHINE_NUM = _clean(getattr(_pt_enums, "ENUM_E_MACHINE", {}))
E_TYPE_NUM = _clean(getattr(_pt_enums, "ENUM_E_TYPE", {}))
P_TYPE_NUM = _clean(getattr(_pt_enums, "ENUM_P_TYPE_BASE", {}))
ST_SHNDX_NUM = _clean(getattr(_pt_enums, "ENUM_ST_SHNDX", {}))
STT_NUM = _clean(getattr(_pt_enums, "ENUM_ST_INFO_TYPE", {}))
STB_NUM = _clean(getattr(_pt_enums, "ENUM_ST_INFO_BIND", {}))
SH_TYPE_BASE = _clean(getattr(_pt_enums, "ENUM_SH_TYPE_BASE", {}))

#: 机器专用节类型表（值是 int，比 BASE 表更全，含 SHT_AARCH64_ATTRIBUTES）
SH_TYPE_BY_MACHINE = {
    183: _clean(getattr(_pt_enums, "ENUM_SH_TYPE_AARCH64", {})),
    62: _clean(getattr(_pt_enums, "ENUM_SH_TYPE_AMD64", {})),
    40: _clean(getattr(_pt_enums, "ENUM_SH_TYPE_ARM", {})),
    8: _clean(getattr(_pt_enums, "ENUM_SH_TYPE_MIPS", {})),
    243: _clean(getattr(_pt_enums, "ENUM_SH_TYPE_RISCV", {})),
}

#: 重定位类型：elftools 给的是「名字 → 数值」，仲裁要用「数值 → 名字」
RELOC_NAME_BY_MACHINE: dict[int, dict[int, str]] = {}
for _machine, _attr in (
    (183, "ENUM_RELOC_TYPE_AARCH64"),
    (62, "ENUM_RELOC_TYPE_x64"),
    (40, "ENUM_RELOC_TYPE_ARM"),
    (3, "ENUM_RELOC_TYPE_i386"),
    (243, "ENUM_RELOC_TYPE_RISCV"),
    (2, "ENUM_RELOC_TYPE_PPC"),
    (21, "ENUM_RELOC_TYPE_PPC64"),
    (22, "ENUM_RELOC_TYPE_S390X"),
    (8, "ENUM_RELOC_TYPE_MIPS"),
):
    RELOC_NAME_BY_MACHINE[_machine] = {
        number: name for name, number in _clean(getattr(_pt_enums, _attr, {})).items()
    }

SHF_ALLOC = 0x2
PF_X, PF_W, PF_R = 0x1, 0x2, 0x4


def strip_gnu(name: str) -> str:
    """把 "SHT_"/"PT_"/"DT_" 前缀与 "GNU_" 这层前缀抹掉，只比「实质名字」。

    DAH 的显示名不带 SHT_/PT_ 前缀（DT_NAMES 里却带 DT_），对 GNU 扩展节有的带
    GNU_ 前缀（GNU_HASH）有的不带（VERNEED）。这些都是显示风格；
    编号映射错（把 verdef 叫成 VERNEED）才是假结果，必须能抓出来。
    """
    text = name.upper()
    for prefix in ("SHT_", "PT_", "DT_", "SHN_", "STB_", "STT_", "R_AARCH64_"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.startswith("GNU_"):
        text = text[4:]
    return text


#: 同一编号的合法同义名（不同实现各叫一个名字，不算错映射）
NUMBER_ALIASES: dict[tuple[str, int], set[str]] = {
    ("DT", 0x20): {"PREINIT_ARRAY", "ENCODING"},
    ("DT", 0x21): {"PREINIT_ARRAYSZ", "PREINIT_ARRAY_SZ"},
    # ARM ABI 里 13 的现代名是 R_ARM_TLS_DESC；pyelftools 用的是废弃旧名 R_ARM_SWI24
    # （binutils 的 arm.h 里两个名字都指向 13，readelf 取哪个看表顺序）
    ("RELOC:ARM", 13): {"R_ARM_TLS_DESC", "R_ARM_SWI24"},
}

#: e_machine 显示名差异（pyelftools 叫 EM_386，DAH 叫 i386）
MACHINE_ALIASES = {"386": "I386", "MIPS": "MIPS", "PPC": "PPC"}

#: pyelftools 0.33 的 AArch64 重定位表与 ABI(IHI0056) 不符的编号。
#: 实测它的表里 1028=TLS_DTPREL64 / 1029=TLS_DTPMOD64（ABI 正好相反），
#: 且 1031-1033 写成 TLS_DTPREL32/TLS_DTPMOD32/TLS_TPREL32（ABI 是 TLSDESC/IRELATIVE，
#: 1033 更是 ABI 未定义、binutils readelf 也报 unrecognized）。
#: 这几项按 ABI 值仲裁，并在报告里明确标注「仲裁器偏差」。
PYELFTOOLS_AARCH64_RELOC_FIX = {
    1028: "R_AARCH64_TLS_DTPMOD64",
    1029: "R_AARCH64_TLS_DTPREL64",
    1031: "R_AARCH64_TLSDESC",
    1032: "R_AARCH64_IRELATIVE",
}


def equate(left: str, right: str, kind: str = "", number: int = 0) -> bool:
    """比较两个类型名：抹掉前缀差异、容忍 64/32 位宽后缀、容忍同义名。"""
    a, b = strip_gnu(left), strip_gnu(right)
    if a == b:
        return True
    alias = NUMBER_ALIASES.get((kind, number))
    if alias and a in alias and b in alias:
        return True
    # 位宽后缀：TLS_DTPMOD vs TLS_DTPMOD64 视为同一个类型
    return re.sub(r"(?:64|32|16|8)$", "", a) == re.sub(r"(?:64|32|16|8)$", "", b)


# ---------------------------------------------------------------------------
# 结果收集
# ---------------------------------------------------------------------------
@dataclass
class Result:
    seq: int
    title: str
    ok: bool
    compared: int
    mismatched: int
    detail: list[str] = field(default_factory=list)
    note: str = ""

    def render(self) -> str:
        tag = "[PASS]" if self.ok else "[FAIL]"
        line = f"{tag} {self.seq}. {self.title}：比对 {self.compared} 项，不一致 {self.mismatched} 项"
        if self.note:
            line += f"（{self.note}）"
        out = [line]
        out.extend(f"        · {item}" for item in self.detail[:28])
        if len(self.detail) > 28:
            out.append(f"        · …另有 {len(self.detail) - 28} 条不一致未显示")
        return "\n".join(out)


RESULTS: list[Result] = []
MAX_DETAIL = 40


def emit(result: Result) -> Result:
    RESULTS.append(result)
    print(result.render(), flush=True)
    return result


def norm_enum(name: Any, *prefixes: str) -> str:
    """把 pyelftools/DAH 的枚举名归一化：SHT_PROGBITS→PROGBITS、STT_FUNC→FUNC…"""
    if not isinstance(name, str):
        return str(name)
    for prefix in prefixes:
        if name.upper().startswith(prefix):
            return name[len(prefix):].upper()
    return name.upper()


def enum_equal(dah_value: Any, pt_value: Any, name_to_num: dict[str, int], prefix: str) -> bool:
    """比较枚举名：DAH 对未收录取值会回退成「编号字符串」，此时按编号比，不按字面比。"""
    text = str(dah_value)
    if text.isdigit():
        want = name_to_num.get(str(pt_value))
        return want is not None and int(text) == want
    return norm_enum(dah_value, prefix) == norm_enum(pt_value, prefix)


# ---------------------------------------------------------------------------
# oracle：只用 pyelftools 的数据重新实现一遍映射
# ---------------------------------------------------------------------------
class Oracle:
    """把 pyelftools 读到的段/节摊平，并重新实现 VA↔偏移、VA→节。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fh = open(path, "rb")
        self.elf = ELFFile(self.fh)
        self.machine_num = E_MACHINE_NUM.get(str(self.elf["e_machine"]), -1)
        self.segments: list[dict[str, Any]] = []
        for seg in self.elf.iter_segments():
            self.segments.append({
                "type": seg["p_type"],
                "type_num": P_TYPE_NUM.get(str(seg["p_type"])),
                "offset": seg["p_offset"],
                "vaddr": seg["p_vaddr"],
                "filesz": seg["p_filesz"],
                "memsz": seg["p_memsz"],
                "flags": seg["p_flags"],
                "align": seg["p_align"],
            })
        self.loads = [s for s in self.segments if s["type"] == "PT_LOAD"]
        self.sections: list[dict[str, Any]] = []
        for sec in self.elf.iter_sections():
            self.sections.append({
                "name": sec.name,
                "type": sec["sh_type"],
                "type_num": self._sht_num(sec["sh_type"]),
                "flags": sec["sh_flags"],
                "addr": sec["sh_addr"],
                "offset": sec["sh_offset"],
                "size": sec["sh_size"],
                "link": sec["sh_link"],
                "info": sec["sh_info"],
                "entsize": sec["sh_entsize"],
                "obj": sec,
            })
        self.file_size = path.stat().st_size

    def _sht_num(self, value: Any) -> int | None:
        """pyelftools 的 sh_type：已知类型给名字字符串，未知给原始 int。"""
        if isinstance(value, int):
            return value
        name = str(value)
        for table in (SH_TYPE_BY_MACHINE.get(self.machine_num) or {}, SH_TYPE_BASE):
            if name in table:
                return table[name]
        return None

    def sht_name(self, number: int) -> str:
        """数值 → pyelftools 那边的节类型名（用于和 DAH 的显示名对齐）。"""
        for table in (SH_TYPE_BY_MACHINE.get(self.machine_num) or {}, SH_TYPE_BASE):
            for name, value in table.items():
                if value == number:
                    return name
        return f"<unknown 0x{number:x}>"

    # ---- 映射（独立实现，只依赖 pyelftools 读到的 p_vaddr/p_offset/p_filesz） ----
    def va_to_off(self, va: int) -> int | None:
        for seg in self.loads:
            start, size = seg["vaddr"], seg["filesz"]
            if size and start <= va < start + size:
                return seg["offset"] + (va - start)
        return None

    def off_to_va(self, off: int) -> int | None:
        for seg in self.loads:
            start, size = seg["offset"], seg["filesz"]
            if size and start <= off < start + size:
                return seg["vaddr"] + (off - start)
        return None

    def segment_of_va(self, va: int) -> dict[str, Any] | None:
        for seg in self.loads:
            if seg["filesz"] and seg["vaddr"] <= va < seg["vaddr"] + seg["filesz"]:
                return seg
        return None

    def section_of_va(self, va: int) -> str:
        """VA 落在哪个**已分配**节（非 ALLOC 节的 sh_addr 无运行时意义，必须排除）。"""
        for sec in self.sections:
            if sec["flags"] & SHF_ALLOC and sec["size"] and sec["addr"] <= va < sec["addr"] + sec["size"]:
                return sec["name"]
        return ""

    def section_of_off(self, off: int) -> str:
        for sec in self.sections:
            if sec["type"] in ("SHT_NOBITS", "SHT_NULL") or not sec["size"]:
                continue
            if sec["offset"] <= off < sec["offset"] + sec["size"]:
                return sec["name"]
        return ""

    # ---- 符号 ----
    def symbol_tables(self) -> dict[str, Any]:
        out = {}
        for name in (".dynsym", ".symtab"):
            sec = self.elf.get_section_by_name(name)
            if sec is not None:
                out[name] = sec
        return out

    def iter_symbols(self):
        """按 (.dynsym 在前, .symtab 在后) 顺序产出 (table, index, symbol)。"""
        for table, sec in self.symbol_tables().items():
            for index in range(sec.num_symbols()):
                yield table.lstrip("."), index, sec.get_symbol(index)

    # ---- 重定位 ----
    def reloc_sections(self) -> list[tuple[str, Any]]:
        out = []
        for name in (".rela.dyn", ".rela.plt", ".rel.dyn", ".rel.plt"):
            sec = self.elf.get_section_by_name(name)
            if sec is not None:
                out.append((name, sec))
        if not out:  # 回退：按 sh_type 找
            for sec in self.sections:
                if sec["type"] in ("SHT_RELA", "SHT_REL") and sec["size"]:
                    out.append((sec["name"], sec["obj"]))
        return out

    def _reloc_symbol_name(self, reloc_section, sym_index: int) -> str:
        link = reloc_section["sh_link"]
        try:
            symtab = self.elf.get_section(link)
        except Exception:
            return ""
        if symtab is None or not hasattr(symtab, "get_symbol"):
            return ""
        try:
            return symtab.get_symbol(sym_index).name
        except Exception:
            return ""

    def iter_relocations(self):
        """产出 (r_offset, type_num, sym_name, section_name, is_rela)。"""
        for name, sec in self.reloc_sections():
            for reloc in sec.iter_relocations():
                yield (
                    reloc["r_offset"],
                    reloc["r_info_type"],
                    self._reloc_symbol_name(sec, reloc["r_info_sym"]),
                    name,
                    reloc.is_RELA(),
                )

    def reloc_type_name(self, type_num: int) -> str:
        table = RELOC_NAME_BY_MACHINE.get(self.machine_num) or {}
        return table.get(type_num, f"R_<{self.machine_num}>_{type_num}")

    def close(self) -> None:
        self.fh.close()


# ---------------------------------------------------------------------------
# DAH 侧辅助
# ---------------------------------------------------------------------------
def dah_same(a: Any, b: Any) -> bool:
    return a == b


def fmt(value: Any) -> str:
    if isinstance(value, int):
        return f"0x{value:x}({value})"
    return repr(value)


# ---------------------------------------------------------------------------
# 合成 ELF（覆盖真实素材缺的三个维度：32 位、SHT_REL、大端）
# ---------------------------------------------------------------------------
#: 各机器用到的三个重定位类型（relative / glob_dat / absolute）
SYNTH_RELOC = {
    183: {"relative": 1027, "glob_dat": 1025, "abs": 258},   # AArch64
    40: {"relative": 23, "glob_dat": 21, "abs": 2},          # ARM
    3: {"relative": 8, "glob_dat": 6, "abs": 1},             # i386
    62: {"relative": 8, "glob_dat": 6, "abs": 1},            # x86_64
    243: {"relative": 3, "glob_dat": 4, "abs": 1},           # RISC-V（4=COPY 占位，结构等价）
}
SYNTH_TEXT_OFF, SYNTH_TEXT_VA, SYNTH_TEXT_SIZE = 0x1000, 0x5000, 0x60
SYNTH_DATA_OFF, SYNTH_DATA_VA, SYNTH_DATA_SIZE = 0x2000, 0x9000, 0x10
SYNTH_BSS_VA, SYNTH_BSS_SIZE = 0x9010, 0x20
# 各节文件偏移必须互不重叠：.dynsym 15*24=0x168，0x200 起 → 到 0x368，重定位表因此放到 0x400
SYNTH_DYNSTR_OFF, SYNTH_DYNSYM_OFF, SYNTH_RELO_OFF = 0x100, 0x200, 0x400
SYNTH_COMMENT_OFF, SYNTH_COMMENT_SIZE = 0x480, 0x20
SYNTH_SHSTR_OFF, SYNTH_SHOFF = 0x2400, 0x2800
SYNTH_FUNC_COUNT = 12


def build_synthetic_elf(*, is64: bool, little: bool, machine: int, use_rela: bool) -> bytes:
    """造一个结构完整的小 ELF：3 个 PT_LOAD（bias 各不相同）、真 .dynsym、真重定位表。

    刻意保留两个「陷阱」：
    - `.comment` 是**非 ALLOC** 节但 sh_addr=0、size>0，落在第一个 PT_LOAD 的低 VA 上；
    - 第 4 条重定位落在 .bss（memsz 内、filesz 外），file_offset 必须换不出来。
    """
    order = "little" if little else "big"
    ehsize = 64 if is64 else 52
    phentsize = 56 if is64 else 32
    shentsize = 64 if is64 else 40
    symsize = 24 if is64 else 16
    rela_size = 24 if is64 else 12
    rel_size = 16 if is64 else 8
    relo_entsize = rela_size if use_rela else rel_size
    phoff = 0x40
    buf = bytearray(SYNTH_SHOFF + shentsize * 9)

    def w(offset: int, value: int, size: int) -> None:
        buf[offset:offset + size] = int(value).to_bytes(size, order)

    # ---- 字符串表 / 符号表 / 重定位表 ----
    names = [f"func{i}" for i in range(SYNTH_FUNC_COUNT)] + ["malloc", "gvar"]
    dynstr = bytearray(b"\x00")
    name_off: dict[str, int] = {}
    for name in names:
        name_off[name] = len(dynstr)
        dynstr += name.encode() + b"\x00"
    buf[SYNTH_DYNSTR_OFF:SYNTH_DYNSTR_OFF + len(dynstr)] = dynstr

    reloc_types = SYNTH_RELOC[machine]
    symbols: list[tuple[int, int, int, int, int, int]] = [(0, 0, 0, 0, 0, 0)]
    for index in range(SYNTH_FUNC_COUNT):
        symbols.append((name_off[f"func{index}"], SYNTH_TEXT_VA + index * 8, 8,
                        0x12, 0, 5))                       # GLOBAL|FUNC -> .text
    symbols.append((name_off["malloc"], 0, 0, 0x12, 0, 0))  # 未定义导入
    symbols.append((name_off["gvar"], SYNTH_DATA_VA + 8, 8, 0x11, 0, 6))  # GLOBAL|OBJECT
    for index, (name_at, value, size, info, other, shndx) in enumerate(symbols):
        base = SYNTH_DYNSYM_OFF + index * symsize
        if is64:
            w(base + 0, name_at, 4)
            w(base + 4, info, 1)
            w(base + 5, other, 1)
            w(base + 6, shndx, 2)
            w(base + 8, value, 8)
            w(base + 16, size, 8)
        else:
            w(base + 0, name_at, 4)
            w(base + 4, value, 4)
            w(base + 8, size, 4)
            w(base + 12, info, 1)
            w(base + 13, other, 1)
            w(base + 14, shndx, 2)

    relocs = [
        (SYNTH_DATA_VA, 0, reloc_types["relative"]),
        (SYNTH_DATA_VA + 8, 13, reloc_types["glob_dat"]),
        (SYNTH_TEXT_VA + 0x40, 1, reloc_types["abs"]),
        (SYNTH_BSS_VA, 0, reloc_types["relative"]),          # 落在 .bss：换不出文件偏移
    ]
    for index, (offset, sym_index, type_num) in enumerate(relocs):
        base = SYNTH_RELO_OFF + index * relo_entsize
        info = ((sym_index << 32) | type_num) if is64 else ((sym_index << 8) | type_num)
        w(base + 0, offset, 8 if is64 else 4)
        # 注意括号：不加括号会变成 (base + 8) if is64 else 4，32 位时写到文件偏移 4
        w(base + (8 if is64 else 4), info, 8 if is64 else 4)
        if use_rela:
            w(base + (16 if is64 else 8), 0, 8 if is64 else 4)

    buf[SYNTH_COMMENT_OFF:SYNTH_COMMENT_OFF + SYNTH_COMMENT_SIZE] = b"synth comment\x00".ljust(
        SYNTH_COMMENT_SIZE, b"\x00")
    for index in range(SYNTH_TEXT_SIZE):
        buf[SYNTH_TEXT_OFF + index] = (0xD503201F >> (8 * (index % 4))) & 0xFF if machine == 183 else index & 0xFF
    buf[SYNTH_DATA_OFF:SYNTH_DATA_OFF + SYNTH_DATA_SIZE] = bytes(range(0x10))

    shstr = bytearray(b"\x00")
    shname: dict[str, int] = {}
    for name in (".dynstr", ".dynsym", ".rela.dyn" if use_rela else ".rel.dyn", ".comment",
                 ".text", ".data", ".bss", ".shstrtab"):
        shname[name] = len(shstr)
        shstr += name.encode() + b"\x00"
    buf[SYNTH_SHSTR_OFF:SYNTH_SHSTR_OFF + len(shstr)] = shstr

    # ---- ELF header ----
    buf[0:4] = b"\x7fELF"
    buf[4] = 2 if is64 else 1
    buf[5] = 1 if little else 2
    buf[6] = 1
    w(16, 3, 2)                      # e_type = ET_DYN
    w(18, machine, 2)
    w(20, 1, 4)
    if is64:
        w(24, SYNTH_TEXT_VA, 8)
        w(32, phoff, 8)
        w(40, SYNTH_SHOFF, 8)
        w(48, 0, 4)
        w(52, ehsize, 2)
        w(54, phentsize, 2)
        w(56, 3, 2)
        w(58, shentsize, 2)
        w(60, 9, 2)
        w(62, 8, 2)
    else:
        w(24, SYNTH_TEXT_VA, 4)
        w(28, phoff, 4)
        w(32, SYNTH_SHOFF, 4)
        w(36, 0, 4)
        w(40, ehsize, 2)
        w(42, phentsize, 2)
        w(44, 3, 2)
        w(46, shentsize, 2)
        w(48, 9, 2)
        w(50, 8, 2)

    # ---- program headers：R / RX / RW（bias = 0 / 0x4000 / 0x7000）----
    loads = [
        (0, 0, SYNTH_COMMENT_OFF + SYNTH_COMMENT_SIZE, SYNTH_COMMENT_OFF + SYNTH_COMMENT_SIZE, PF_R),
        (SYNTH_TEXT_OFF, SYNTH_TEXT_VA, SYNTH_TEXT_SIZE, SYNTH_TEXT_SIZE, PF_R | PF_X),
        (SYNTH_DATA_OFF, SYNTH_DATA_VA, SYNTH_DATA_SIZE,
         SYNTH_DATA_SIZE + SYNTH_BSS_SIZE, PF_R | PF_W),
    ]
    for index, (offset, vaddr, filesz, memsz, flags) in enumerate(loads):
        base = phoff + index * phentsize
        if is64:
            w(base + 0, 1, 4)
            w(base + 4, flags, 4)
            w(base + 8, offset, 8)
            w(base + 16, vaddr, 8)
            w(base + 24, vaddr, 8)
            w(base + 32, filesz, 8)
            w(base + 40, memsz, 8)
            w(base + 48, 0x1000, 8)
        else:
            w(base + 0, 1, 4)
            w(base + 4, offset, 4)
            w(base + 8, vaddr, 4)
            w(base + 12, vaddr, 4)
            w(base + 16, filesz, 4)
            w(base + 20, memsz, 4)
            w(base + 24, flags, 4)
            w(base + 28, 0x1000, 4)

    # ---- section headers ----
    SHT_PROGBITS, SHT_SYMTAB, SHT_STRTAB, SHT_RELA, SHT_NOBITS, SHT_DYNSYM, SHT_REL = 1, 2, 3, 4, 8, 11, 9
    sections = [
        # name, type, flags, addr, offset, size, link, info, entsize
        (0, 0, 0, 0, 0, 0, 0, 0, 0),
        (shname[".dynstr"], SHT_STRTAB, SHF_ALLOC, SYNTH_DYNSTR_OFF, SYNTH_DYNSTR_OFF,
         len(dynstr), 0, 0, 0),
        (shname[".dynsym"], SHT_DYNSYM, SHF_ALLOC, SYNTH_DYNSYM_OFF, SYNTH_DYNSYM_OFF,
         symsize * len(symbols), 1, 1, symsize),
        (shname[".rela.dyn" if use_rela else ".rel.dyn"], SHT_RELA if use_rela else SHT_REL,
         SHF_ALLOC, SYNTH_RELO_OFF, SYNTH_RELO_OFF, relo_entsize * len(relocs), 2, 0, relo_entsize),
        (shname[".comment"], SHT_PROGBITS, 0, 0, SYNTH_COMMENT_OFF, SYNTH_COMMENT_SIZE, 0, 0, 0),
        (shname[".text"], SHT_PROGBITS, SHF_ALLOC | 0x4, SYNTH_TEXT_VA, SYNTH_TEXT_OFF,
         SYNTH_TEXT_SIZE, 0, 0, 0),
        (shname[".data"], SHT_PROGBITS, SHF_ALLOC | 0x1, SYNTH_DATA_VA, SYNTH_DATA_OFF,
         SYNTH_DATA_SIZE, 0, 0, 0),
        (shname[".bss"], SHT_NOBITS, SHF_ALLOC | 0x1, SYNTH_BSS_VA,
         SYNTH_DATA_OFF + SYNTH_DATA_SIZE, SYNTH_BSS_SIZE, 0, 0, 0),
        (shname[".shstrtab"], SHT_STRTAB, 0, 0, SYNTH_SHSTR_OFF, len(shstr), 0, 0, 0),
    ]
    for index, (name_at, sh_type, flags, addr, offset, size, link, info, entsize) in enumerate(sections):
        base = SYNTH_SHOFF + index * shentsize
        w(base + 0, name_at, 4)
        w(base + 4, sh_type, 4)
        if is64:
            w(base + 8, flags, 8)
            w(base + 16, addr, 8)
            w(base + 24, offset, 8)
            w(base + 32, size, 8)
            w(base + 40, link, 4)
            w(base + 44, info, 4)
            w(base + 48, 8, 8)
            w(base + 56, entsize, 8)
        else:
            w(base + 8, flags, 4)
            w(base + 12, addr, 4)
            w(base + 16, offset, 4)
            w(base + 20, size, 4)
            w(base + 24, link, 4)
            w(base + 28, info, 4)
            w(base + 32, 4, 4)
            w(base + 36, entsize, 4)
    return bytes(buf)


SYNTH_VARIANTS = (
    ("synth32-arm-le.so", dict(is64=False, little=True, machine=40, use_rela=False)),
    ("synth32-x86-le.so", dict(is64=False, little=True, machine=3, use_rela=False)),
    ("synth64-aarch64-be.so", dict(is64=True, little=False, machine=183, use_rela=True)),
    ("synth64-x86_64-le.so", dict(is64=True, little=True, machine=62, use_rela=True)),
    ("synth64-riscv-le.so", dict(is64=True, little=True, machine=243, use_rela=True)),
)


def make_synthetic_files(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    made = []
    for filename, options in SYNTH_VARIANTS:
        path = directory / filename
        path.write_bytes(build_synthetic_elf(**options))
        made.append(path)
    return made


# ---------------------------------------------------------------------------
# 重定位类型名探针：一条重定位放一个类型编号，交给 readelf 报名字
# ---------------------------------------------------------------------------
READELF_CANDIDATES = (
    r"<msys2-root>\ucrt64\bin\readelf.exe",
    "readelf",
)
#: 探针里第 i 条重定位的 r_offset
PROBE_RELOC_VA = 0x1000


def find_readelf() -> str | None:
    import shutil
    for candidate in READELF_CANDIDATES:
        if Path(candidate).exists():
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    return None


def build_reloc_probe(*, machine: int, is64: bool, little: bool, types: list[int],
                      use_rela: bool) -> tuple[bytes, int, int]:
    """造一个只含「每类型一条重定位」的 ET_REL，返回 (字节, 首条 r_offset, 条目步长)。

    每条第 i 个类型的 r_offset 固定写成 ``PROBE_RELOC_VA + i*8``，方便从 readelf
    输出里按偏移反查是哪条类型。
    """
    order = "little" if little else "big"
    ehsize = 64 if is64 else 52
    shentsize = 64 if is64 else 40
    symsize = 24 if is64 else 16
    entsize = (24 if is64 else 12) if use_rela else (16 if is64 else 8)
    sym_off = 0x40
    relo_off = sym_off + symsize
    shstr_off = 0x1080
    shoff = 0x2000
    shstr = b"\x00.dynsym\x00.rela.dyn\x00.rel.dyn\x00.shstrtab\x00"
    buf = bytearray(shoff + shentsize * 4)

    def w(offset: int, value: int, size: int) -> None:
        buf[offset:offset + size] = int(value).to_bytes(size, order)

    buf[0:4] = b"\x7fELF"
    buf[4] = 2 if is64 else 1
    buf[5] = 1 if little else 2
    buf[6] = 1
    w(16, 1, 2)                      # e_type = ET_REL（只比类型名，不需要可加载段）
    w(18, machine, 2)
    w(20, 1, 4)
    if is64:
        w(40, shoff, 8)
        w(52, ehsize, 2)
        w(58, shentsize, 2)
        w(60, 4, 2)
        w(62, 3, 2)
    else:
        w(32, shoff, 4)
        w(40, ehsize, 2)
        w(46, shentsize, 2)
        w(48, 4, 2)
        w(50, 3, 2)

    # .dynsym 只有一条空符号
    for index, type_num in enumerate(types):
        base = relo_off + index * entsize
        info = ((0 << 32) | type_num) if is64 else ((0 << 8) | type_num)
        w(base + 0, PROBE_RELOC_VA + index * 8, 8 if is64 else 4)
        w(base + (8 if is64 else 4), info, 8 if is64 else 4)
        if use_rela:
            w(base + (16 if is64 else 8), 0, 8 if is64 else 4)

    buf[shstr_off:shstr_off + len(shstr)] = shstr
    relo_name = 9 if use_rela else 19
    sections = (
        (0, 0, 0, 0, 0),
        (1, 11, 0x2, sym_off, symsize),                                  # .dynsym
        (relo_name, 4 if use_rela else 9, 0, relo_off, entsize * len(types)),  # .rela.dyn/.rel.dyn
        (28, 3, 0, shstr_off, len(shstr)),                               # .shstrtab
    )
    for index, (name_at, sh_type, flags, offset, size) in enumerate(sections):
        base = shoff + index * shentsize
        w(base + 0, name_at, 4)
        w(base + 4, sh_type, 4)
        if is64:
            w(base + 8, flags, 8)
            w(base + 24, offset, 8)
            w(base + 32, size, 8)
            w(base + 48, 8, 8)
            w(base + 56, (entsize if sh_type in (4, 9) else (symsize if sh_type == 11 else 0)), 8)
        else:
            w(base + 8, flags, 4)
            w(base + 16, offset, 4)
            w(base + 20, size, 4)
            w(base + 32, 4, 4)
            w(base + 36, (entsize if sh_type in (4, 9) else (symsize if sh_type == 11 else 0)), 4)
    return bytes(buf), relo_off, entsize


def readelf_reloc_names(readelf: str, path: Path) -> dict[int, str]:
    """跑 readelf -rW，把 (r_offset → 类型名) 抓出来。"""
    import subprocess
    proc = subprocess.run([readelf, "-rW", str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0 and not proc.stdout:
        raise RuntimeError(f"readelf 失败：{proc.stderr[:200]}")
    found: dict[int, str] = {}
    pattern = re.compile(r"^\s*([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+(\S+)")
    for line in proc.stdout.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        offset = int(match.group(1), 16)
        found[offset] = match.group(3)
    return found


def check_readelf_names(directory: Path) -> Result:
    """用 GNU readelf 当第三方仲裁器，逐条核对 DAH 的重定位类型名表。"""
    readelf = find_readelf()
    if readelf is None:
        return Result(12, "readelf 第三方名称仲裁", True, 0, 0,
                      [], "未找到 readelf，跳过（INFO：riscv 表因此无法交叉验证）")
    detail: list[str] = []
    bad = 0
    compared = 0
    per_machine = []
    for machine, (prefix, table) in sorted(dah_elf.RELOC_TYPES.items()):
        is64 = machine not in (3, 40)
        little = True
        use_rela = is64
        numbers = sorted(table)
        payload, relo_off, entsize = build_reloc_probe(
            machine=machine, is64=is64, little=little, types=numbers, use_rela=use_rela
        )
        probe = directory / f"probe_{machine}.o"
        probe.write_bytes(payload)
        try:
            names = readelf_reloc_names(readelf, probe)
        except Exception as exc:  # noqa: BLE001
            detail.append(f"machine {machine}: readelf 调用失败 {exc}")
            bad += 1
            continue
        ok_count = 0
        for index, type_num in enumerate(numbers):
            want = names.get(PROBE_RELOC_VA + index * 8)
            if want is None:
                continue
            compared += 1
            dah_name = f"R_{prefix}_{table[type_num][0]}"
            if equate(dah_name, want, f"RELOC:{prefix}", type_num):
                ok_count += 1
                continue
            bad += 1
            detail.append(f"RELOC_TYPES[{machine}][{type_num}]：DAH={dah_name!r} readelf={want!r}")
        per_machine.append(f"{prefix}:{ok_count}/{len(numbers)}")
    note = ("readelf " + readelf + " 逐条对账；" + "、".join(per_machine))
    return Result(12, "readelf 第三方名称仲裁（含 RISC-V）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 1：ELF 头
# ---------------------------------------------------------------------------
def check_header(oracle: Oracle, blob: bytes, path: Path) -> Result:
    info = dah_elf.info(blob)
    detail: list[str] = []
    compared = 0
    bad = 0
    if not info.get("ok"):
        return Result(1, "ELF 头", False, 0, 1, [f"info() 返回失败：{info.get('error')}"])

    o = oracle.elf
    expect = {
        "class": o.elfclass,
        "endian": "little" if o.little_endian else "big",
        "machine": MACHINE_ALIASES.get(norm_enum(o["e_machine"], "EM_"),
                                       norm_enum(o["e_machine"], "EM_")),
        "type": norm_enum(o["e_type"], "ET_"),
        "entry": o["e_entry"],
        "machine_raw": oracle.machine_num,
        "type_raw": E_TYPE_NUM.get(str(o["e_type"])),
    }
    got = {
        "class": info.get("class"),
        "endian": info.get("endian"),
        "machine": MACHINE_ALIASES.get(str(info.get("machine") or "").upper(),
                                       str(info.get("machine") or "").upper()),
        "type": str(info.get("type") or "").upper(),
        "entry": info.get("entry"),
        "machine_raw": info.get("machine_raw"),
        "type_raw": info.get("type_raw"),
    }
    labels = {
        "class": "EI_CLASS（32/64）",
        "endian": "EI_DATA（端序）",
        "machine": "e_machine 名字",
        "type": "e_type 名字",
        "entry": "e_entry 入口",
        "machine_raw": "e_machine 数值",
        "type_raw": "e_type 数值",
    }
    for key, want in expect.items():
        compared += 1
        if not dah_same(got[key], want):
            bad += 1
            detail.append(f"{labels[key]}：DAH={fmt(got[key])} pyelftools={fmt(want)}")
    # 表规模
    for key, want in (("segments", o.num_segments()), ("sections", o.num_sections())):
        compared += 1
        have = (info.get("counts") or {}).get(key)
        if have != want:
            bad += 1
            detail.append(f"counts.{key}：DAH={have} pyelftools={want}")
    note = f"{info.get('format')} {info.get('machine')} {info.get('type')} entry=0x{int(info.get('entry') or 0):x}"
    return Result(1, "ELF 头（class/endian/machine/entry/e_type）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 2：节表全量对账
# ---------------------------------------------------------------------------
def check_sections(oracle: Oracle, blob: bytes, path: Path) -> Result:
    rows = dah_elf.sections(blob)
    if isinstance(rows, dict):
        return Result(2, "节表全量对账", False, 0, 1, [f"sections() 失败：{rows.get('error')}"])
    detail: list[str] = []
    bad = 0
    compared = 0
    if len(rows) != len(oracle.sections):
        detail.append(f"节数量：DAH={len(rows)} pyelftools={len(oracle.sections)}")
        bad += 1
    compared += 1
    extra_fields = (
        ("sh_flags", "flags_raw", lambda row: row["flags_raw"], lambda sec: sec["flags"]),
        ("sh_link", "link", lambda row: row["link"], lambda sec: sec["link"]),
        ("sh_info", "info", lambda row: row["info"], lambda sec: sec["info"]),
        ("sh_entsize", "entsize", lambda row: row["entsize"], lambda sec: sec["entsize"]),
    )
    for index in range(min(len(rows), len(oracle.sections))):
        row = rows[index]
        sec = oracle.sections[index]
        compared += 5
        # name
        if row["name"] != sec["name"]:
            bad += 1
            detail.append(f"节#{index} name：DAH={row['name']!r} pyelftools={sec['name']!r}")
        # sh_type：① 原始数值必须一致 ② 显示名必须指向同一类型
        want_num = sec["type_num"]
        have_num = row.get("type_raw")
        if want_num is not None and have_num != want_num:
            bad += 1
            detail.append(
                f"节#{index}({sec['name']}) sh_type 数值：DAH=0x{int(have_num or 0):x} pyelftools=0x{want_num:x}"
            )
        pt_name = oracle.sht_name(want_num) if want_num is not None else str(sec["type"])
        dah_name = str(row.get("type") or "")
        if not equate(dah_name, pt_name, "SHT", want_num or 0):
            bad += 1
            detail.append(
                f"节#{index}({sec['name']}) sh_type 名字：DAH={dah_name!r} pyelftools={pt_name!r}"
                f"（数值 0x{int(have_num or 0):x}）→ 疑似 SHT_NAMES 编号映射错/缺条目"
            )
        for key, field_name, getter_row, getter_sec in (
            ("sh_addr", "addr", lambda r: r["addr"], lambda s: s["addr"]),
            ("sh_offset", "offset", lambda r: r["offset"], lambda s: s["offset"]),
            ("sh_size", "size", lambda r: r["size"], lambda s: s["size"]),
        ):
            have, want = getter_row(row), getter_sec(sec)
            if have != want:
                bad += 1
                detail.append(f"节#{index}({sec['name']}) {key}：DAH={fmt(have)} pyelftools={fmt(want)}")
        # 其余字段（不计入 required 5 项，但同样要一致）
        for key, field_name, getter_row, getter_sec in extra_fields:
            compared += 1
            have, want = getter_row(row), getter_sec(sec)
            if have != want:
                bad += 1
                detail.append(f"节#{index}({sec['name']}) {key}：DAH={fmt(have)} pyelftools={fmt(want)}")
    note = f"{len(rows)} 节（含空节），逐节比 name/sh_type/sh_addr/sh_offset/sh_size + flags/link/info/entsize"
    return Result(2, "节表全量对账", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 3：程序头（PT_LOAD）对账
# ---------------------------------------------------------------------------
def check_segments(oracle: Oracle, blob: bytes, path: Path) -> Result:
    info = dah_elf.info(blob)
    if not info.get("ok"):
        return Result(3, "程序头对账", False, 0, 1, [f"info() 失败：{info.get('error')}"])
    segs = info.get("segments") or []
    detail: list[str] = []
    bad = 0
    compared = 0
    if len(segs) != len(oracle.segments):
        bad += 1
        detail.append(f"程序头数量：DAH={len(segs)} pyelftools={len(oracle.segments)}")
    compared += 1
    dah_loads = [s for s in segs if norm_enum(s.get("type"), "PT_") == "LOAD"]
    compared += 1
    if len(dah_loads) != len(oracle.loads):
        bad += 1
        detail.append(f"PT_LOAD 数量：DAH={len(dah_loads)} pyelftools={len(oracle.loads)}")
    for index in range(min(len(segs), len(oracle.segments))):
        have = segs[index]
        want = oracle.segments[index]
        compared += 5
        if norm_enum(have.get("type"), "PT_") != norm_enum(want["type"], "PT_"):
            bad += 1
            detail.append(f"段#{index} p_type：DAH={have.get('type')!r} pyelftools={want['type']!r}")
        for key, field in (("p_offset", "offset"), ("p_vaddr", "vaddr"),
                           ("p_filesz", "filesz"), ("p_memsz", "memsz")):
            if have.get(field) != want[field]:
                bad += 1
                detail.append(f"段#{index} {key}：DAH={fmt(have.get(field))} pyelftools={fmt(want[field])}")
        # 附带字段
        for key, field, want_field in (("p_flags", "flags_raw", "flags"), ("p_align", "align", "align")):
            compared += 1
            if have.get(field) != want[want_field]:
                bad += 1
                detail.append(f"段#{index} {key}：DAH={fmt(have.get(field))} pyelftools={fmt(want[want_field])}")
        # bias 必须等于 p_vaddr - p_offset
        compared += 1
        expect_bias = (want["vaddr"] - want["offset"]) if want["filesz"] else 0
        if int(have.get("bias") or 0) != expect_bias:
            bad += 1
            detail.append(
                f"段#{index} bias：DAH={fmt(int(have.get('bias') or 0))} "
                f"pyelftools(p_vaddr-p_offset)={fmt(expect_bias)}"
            )
    note = f"{len(segs)} 个程序头，其中 PT_LOAD {len(dah_loads)} 个"
    return Result(3, "程序头 PT_LOAD 对账（type/offset/vaddr/filesz/memsz/bias）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 4：VA ↔ 文件偏移（最重要）
# ---------------------------------------------------------------------------
def build_va_cases(oracle: Oracle, rng: random.Random, need: int) -> list[tuple[int, str]]:
    """构造覆盖段首/段尾/段中/节首节尾/.bss/越界的 VA 用例。"""
    cases: list[tuple[int, str]] = []
    for seg in oracle.loads:
        vaddr, filesz, memsz = seg["vaddr"], seg["filesz"], seg["memsz"]
        if filesz:
            for delta, tag in (
                (0, "段首"),
                (1, "段首+1"),
                (filesz // 4, "段1/4"),
                (filesz // 2, "段中"),
                (3 * filesz // 4, "段3/4"),
                (filesz - 1, "段尾-1"),
            ):
                cases.append((vaddr + delta, f"LOAD@{vaddr:#x} {tag}"))
        cases.append((vaddr + filesz, f"LOAD@{vaddr:#x} 段尾(不含)"))
        if memsz > filesz:
            cases.append((vaddr + filesz + 7, f"LOAD@{vaddr:#x} memsz内/filesz外(.bss)"))
        if vaddr:
            cases.append((vaddr - 1, f"LOAD@{vaddr:#x} 段首前1"))
        else:
            # 第一个 PT_LOAD 通常 vaddr=0：低地址区正是「非 ALLOC 节 addr=0」陷阱的高发区
            for low in (0, 1, 8, 0x10, 0x18, 0x1F):
                cases.append((low, "LOAD@0x0 低地址(非ALLOC节陷阱区)"))
    for sec in oracle.sections:
        if sec["flags"] & SHF_ALLOC and sec["size"] and sec["addr"]:
            cases.append((sec["addr"], f"节首 {sec['name']}"))
            cases.append((sec["addr"] + sec["size"] - 1, f"节尾 {sec['name']}"))
    # 段间空洞 / 超出所有段
    top = max((s["vaddr"] + s["memsz"]) for s in oracle.loads) if oracle.loads else 0
    cases.append((top + 0x1000, "所有段之外"))
    loadable = [s for s in oracle.loads if s["filesz"]]
    while len(cases) < need and loadable:
        seg = rng.choice(loadable)
        cases.append((seg["vaddr"] + rng.randrange(seg["filesz"]), "随机(段内)"))
    seen: set[int] = set()
    unique = []
    for va, tag in cases:
        if va < 0 or va in seen:
            continue
        seen.add(va)
        unique.append((va, tag))
    return unique


def check_va(oracle: Oracle, blob: bytes, path: Path, rng: random.Random, need: int = 240) -> Result:
    cases = build_va_cases(oracle, rng, need)
    detail: list[str] = []
    bad = 0
    compared = 0
    buckets = collections.Counter()
    # 已知的历史坑：硬编码 off = va - 0x4000（只对某一个段成立）
    hardcoded_hits = 0
    for va, tag in cases:
        result = dah_elf.resolve(blob, hex(va), "va")
        compared += 1
        want = oracle.va_to_off(va)
        if not result.get("ok"):
            if want is not None:
                bad += 1
                detail.append(f"VA {va:#x} [{tag}]：DAH 报失败({result.get('error')})，pyelftools 可映射到 {want:#x}")
            else:
                buckets["两边都不可映射"] += 1
            continue
        have = result.get("offset")
        if have != want:
            bad += 1
            seg = oracle.segment_of_va(va)
            detail.append(
                f"VA {va:#x} [{tag}]：DAH offset={fmt(have)} pyelftools={fmt(want)}"
                + (f"（应落在 LOAD vaddr={seg['vaddr']:#x} off={seg['offset']:#x}）" if seg else "")
            )
            if have is not None and have == va - 0x4000:
                hardcoded_hits += 1
            continue
        buckets["offset 一致"] += 1
        # 落在哪个节：只允许已分配节（非 ALLOC 节的 sh_addr 无运行时意义）
        want_section = oracle.section_of_va(va)
        if (result.get("section") or "") != want_section:
            bad += 1
            detail.append(
                f"VA {va:#x} [{tag}] section：DAH={result.get('section')!r} pyelftools={want_section!r}"
                "（疑似 section_of_va 未过滤 SHF_ALLOC，或线性扫描在重叠节上取错）"
            )
        # bias 必须等于 p_vaddr - p_offset
        seg = oracle.segment_of_va(va)
        if seg is not None:
            compared += 1
            if int(result.get("bias") or 0) != seg["vaddr"] - seg["offset"]:
                bad += 1
                detail.append(
                    f"VA {va:#x} bias：DAH={fmt(int(result.get('bias') or 0))} "
                    f"pyelftools={fmt(seg['vaddr'] - seg['offset'])}"
                )
        if have is not None:
            # 反算必须闭合：offset→va 回到原值
            back = oracle.off_to_va(have)
            compared += 1
            if back != va:
                bad += 1
                detail.append(f"VA {va:#x} 反算：pyelftools offset {have:#x} → VA {back!r}，未回到原值")
    # 反向：offset → VA
    offs = []
    for seg in oracle.loads:
        if not seg["filesz"]:
            continue
        for delta in (0, 1, seg["filesz"] // 2, seg["filesz"] - 1):
            offs.append(seg["offset"] + delta)
    rng.shuffle(offs)
    for off in offs[:60]:
        compared += 1
        result = dah_elf.resolve(blob, hex(off), "offset")
        want = oracle.off_to_va(off)
        if not result.get("ok") or result.get("va") != want:
            bad += 1
            detail.append(
                f"offset {off:#x}：DAH={'失败:' + str(result.get('error')) if not result.get('ok') else fmt(result.get('va'))} "
                f"pyelftools={fmt(want)}"
            )
    note = (
        f"正向 {len(cases)} 个 VA + 反向 {min(60, len(offs))} 个 offset；"
        f"{dict(buckets)}；命中『va-0x4000』硬编码特征 {hardcoded_hits} 次"
        if hardcoded_hits
        else f"正向 {len(cases)} 个 VA + 反向 {min(60, len(offs))} 个 offset；{dict(buckets)}"
    )
    return Result(4, "VA↔文件偏移换算 + 所在节", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 5：符号表全量对账
# ---------------------------------------------------------------------------
def check_symbols(oracle: Oracle, blob: bytes, path: Path, rng: random.Random) -> Result:
    elf = dah_elf.Elf(blob)
    grouped: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for sym in elf.symbols_list:
        grouped[sym["table"]].append(sym)
    detail: list[str] = []
    bad = 0
    compared = 0
    oracle_tables = oracle.symbol_tables()
    counts_note = []
    for table in ("dynsym", "symtab"):
        sec = oracle_tables.get("." + table)
        want_n = sec.num_symbols() if sec is not None else 0
        have_n = len(grouped.get(table) or [])
        counts_note.append(f"{table}={want_n}")
        compared += 1
        if have_n != want_n:
            bad += 1
            detail.append(f".{table} 条目数：DAH={have_n} pyelftools={want_n}")
    # 全量逐条比对（大文件也只有几千条，比抽样更强）
    for table, index, sym in oracle.iter_symbols():
        rows = grouped.get(table) or []
        compared += 6
        if index >= len(rows):
            bad += 1
            detail.append(f".{table}[{index}]：DAH 缺条目（pyelftools name={sym.name!r}）")
            continue
        row = rows[index]
        if row["name"] != sym.name:
            bad += 1
            detail.append(f".{table}[{index}] name：DAH={row['name']!r} pyelftools={sym.name!r}")
        # st_shndx：pyelftools 对 SHN_UNDEF/SHN_ABS/SHN_COMMON 给的是字符串
        want_shndx = sym["st_shndx"]
        if isinstance(want_shndx, str):
            want_shndx = ST_SHNDX_NUM.get(want_shndx, want_shndx)
        for key, have, want in (
            ("st_value", row["value"], sym["st_value"]),
            ("st_size", row["size"], sym["st_size"]),
            ("st_shndx", row["shndx"], want_shndx),
        ):
            if have != want:
                bad += 1
                detail.append(f".{table}[{index}]({sym.name}) {key}：DAH={fmt(have)} pyelftools={fmt(want)}")
        if not enum_equal(row["type"], sym["st_info"]["type"], STT_NUM, "STT_"):
            bad += 1
            detail.append(
                f".{table}[{index}]({sym.name}) st_info.type：DAH={row['type']!r} "
                f"pyelftools={sym['st_info']['type']!r}"
            )
        if not enum_equal(row["bind"], sym["st_info"]["bind"], STB_NUM, "STB_"):
            bad += 1
            detail.append(
                f".{table}[{index}]({sym.name}) st_info.bind：DAH={row['bind']!r} "
                f"pyelftools={sym['st_info']['bind']!r}"
            )
    note = "全量逐条（" + ", ".join(counts_note) + "），比 name/value/size/type/bind/shndx"
    return Result(5, "符号表全量对账（.dynsym/.symtab）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 6：重定位对账
# ---------------------------------------------------------------------------
def check_relocations(oracle: Oracle, blob: bytes, path: Path, rng: random.Random,
                      triple_cap: int = 4000) -> Result:
    t0 = time.time()
    # ---- oracle 侧：全量统计 + offset→(type, symbol) 映射 ----
    type_counter: collections.Counter = collections.Counter()
    kind_counter: collections.Counter = collections.Counter()
    oracle_map: dict[int, tuple[int, str, str]] = {}
    total_oracle = 0
    for off, type_num, sym_name, sec_name, _is_rela in oracle.iter_relocations():
        total_oracle += 1
        type_counter[type_num] += 1
        kind_counter[sec_name] += 1
        oracle_map[off] = (type_num, sym_name, sec_name)
    t_oracle = time.time() - t0

    # ---- DAH 侧：流式逐条比对（不整表落内存） ----
    elf = dah_elf.Elf(blob)
    detail: list[str] = []
    bad = 0
    compared = 0
    dah_total = 0
    dah_types: collections.Counter = collections.Counter()
    dah_kinds: collections.Counter = collections.Counter()
    missing = 0
    unknown_offsets = 0
    unmapped_expect = 0
    unmapped_have = 0
    t1 = time.time()
    for entry in elf._reloc_entries():
        dah_total += 1
        dah_types[entry["type_num"]] += 1
        dah_kinds[entry["reloc_section"] or f".{entry['kind']}"] += 1
        va = entry["offset_va"]
        want = oracle_map.get(va)
        if want is None:
            unknown_offsets += 1
            if len(detail) < MAX_DETAIL:
                detail.append(f"r_offset {va:#x}：DAH 有这条，pyelftools 没有")
            bad += 1
            continue
        want_type, want_sym, want_sec = want
        compared += 3
        if entry["type_num"] != want_type:
            bad += 1
            if len(detail) < MAX_DETAIL:
                detail.append(
                    f"r_offset {va:#x} 类型：DAH={entry['type']}({entry['type_num']}) "
                    f"pyelftools={oracle.reloc_type_name(want_type)}({want_type})"
                )
        else:
            want_name = oracle.reloc_type_name(want_type)
            if entry["type"] != want_name and not want_name.startswith("R_<"):
                bad += 1
                if len(detail) < MAX_DETAIL:
                    detail.append(f"r_offset {va:#x} 类型名：DAH={entry['type']!r} pyelftools={want_name!r}")
        if entry["symbol"] != want_sym:
            bad += 1
            if len(detail) < MAX_DETAIL:
                detail.append(
                    f"r_offset {va:#x} 符号：DAH={entry['symbol']!r} pyelftools={want_sym!r}"
                )
        # file_offset 必须按 PT_LOAD 换来
        expect_off = oracle.va_to_off(va)
        compared += 1
        if entry["file_offset"] != expect_off:
            bad += 1
            if len(detail) < MAX_DETAIL:
                detail.append(
                    f"r_offset {va:#x} file_offset：DAH={fmt(entry['file_offset'])} "
                    f"pyelftools={fmt(expect_off)}"
                )
        # kind 必须与所在重定位节一致（.rela.plt/.rel.plt → plt）
        compared += 1
        if ".plt" in want_sec:
            expect_kind = "plt"
        elif want_sec.startswith(".rel."):
            expect_kind = "rel"
        else:
            expect_kind = "rela"
        if entry["kind"] != expect_kind:
            bad += 1
            if len(detail) < MAX_DETAIL:
                detail.append(f"r_offset {va:#x} kind：DAH={entry['kind']!r} 期望={expect_kind!r}（{want_sec}）")
        if entry["file_offset"] is None:
            unmapped_have += 1
        if expect_off is None:
            unmapped_expect += 1
    t_dah = time.time() - t1
    missing = len(oracle_map) - (dah_total - unknown_offsets)

    compared += 1
    if dah_total != total_oracle:
        bad += 1
        detail.append(f"重定位总数：DAH={dah_total} pyelftools={total_oracle}")
    # 类型分布全量比对
    for type_num, want_count in sorted(type_counter.items()):
        compared += 1
        have = dah_types.get(type_num, 0)
        if have != want_count:
            bad += 1
            detail.append(
                f"类型 {oracle.reloc_type_name(type_num)}({type_num}) 数量：DAH={have} pyelftools={want_count}"
            )
    for type_num, have in sorted(dah_types.items()):
        if type_num not in type_counter:
            bad += 1
            detail.append(f"DAH 多出类型 {type_num}（pyelftools 无，共 {have} 条）")
    if missing:
        bad += 1
        detail.append(f"DAH 漏掉的 r_offset 数量：{missing}")
    # 与公开 API 的汇总口径对账
    summary = dah_elf.reloc_summary(blob, top=64)
    compared += 2
    if summary.get("total") != total_oracle:
        bad += 1
        detail.append(f"reloc_summary.total：DAH={summary.get('total')} pyelftools={total_oracle}")
    dah_by_type = {item["type_num"]: item["count"] for item in (summary.get("by_type") or [])}
    if dah_by_type != dict(type_counter):
        bad += 1
        detail.append(f"reloc_summary.by_type：DAH={dah_by_type} pyelftools={dict(type_counter)}")
    compared += 2
    if summary.get("unmapped") != unmapped_expect:
        bad += 1
        detail.append(f"reloc_summary.unmapped：DAH={summary.get('unmapped')} pyelftools={unmapped_expect}")
    if summary.get("kinds") != {"rela": kind_counter.get(".rela.dyn", 0),
                                "rel": kind_counter.get(".rel.dyn", 0),
                                "plt": kind_counter.get(".rela.plt", 0) + kind_counter.get(".rel.plt", 0)}:
        bad += 1
        detail.append(
            f"reloc_summary.kinds：DAH={summary.get('kinds')} pyelftools="
            f"{ {'rela': kind_counter.get('.rela.dyn', 0), 'rel': kind_counter.get('.rel.dyn', 0), 'plt': kind_counter.get('.rela.plt', 0) + kind_counter.get('.rel.plt', 0)} }"
        )

    # ---- 公开 API relocations() 的前 N 条（证明公开入口与本脚本流式读取一致） ----
    cap = min(triple_cap, 2000)
    listed = dah_elf.relocations(blob, limit=cap)
    compared += 1
    if not listed.get("ok"):
        bad += 1
        detail.append(f"relocations() 失败：{listed.get('error')}")
    else:
        rows = listed.get("relocations") or []
        compared += 1
        if int(listed.get("total") or 0) != total_oracle:
            bad += 1
            detail.append(f"relocations().total：DAH={listed.get('total')} pyelftools={total_oracle}")
        for row in rows:
            compared += 2
            want = oracle_map.get(row["offset_va"])
            if want is None:
                bad += 1
                detail.append(f"relocations() r_offset {row['offset_va']:#x}：pyelftools 无")
                continue
            if row["type_num"] != want[0]:
                bad += 1
                detail.append(f"relocations() r_offset {row['offset_va']:#x} 类型号 DAH={row['type_num']} ≠ {want[0]}")
            if row["symbol"] != want[1]:
                bad += 1
                detail.append(f"relocations() r_offset {row['offset_va']:#x} 符号 DAH={row['symbol']!r} ≠ {want[1]!r}")
        compared += 1
        if len(rows) != min(cap, total_oracle):
            bad += 1
            detail.append(f"relocations(limit={cap}) 返回条数：DAH={len(rows)} 期望={min(cap, total_oracle)}")

    note = (
        f"全量 {total_oracle} 条（oracle {t_oracle:.2f}s / DAH {t_dah:.2f}s）；"
        f"类型 {len(type_counter)} 种全量对账；公开 relocations() 前 {len(listed.get('relocations') or []) if listed.get('ok') else 0} 条另比"
    )
    return Result(6, "重定位全量对账（偏移/类型/符号/落地偏移/kind）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 7：elf-reloc-at / elf-reloc-sym
# ---------------------------------------------------------------------------
def check_reloc_lookup(oracle: Oracle, blob: bytes, path: Path, rng: random.Random,
                       need: int = 12) -> Result:
    detail: list[str] = []
    bad = 0
    compared = 0

    # 收集 oracle 全量（用于挑样本 + 校验 reloc-sym 的 VA 集合）
    by_symbol: dict[str, list[int]] = collections.defaultdict(list)
    offsets: list[tuple[int, int, str]] = []
    for off, type_num, sym_name, sec_name, _is_rela in oracle.iter_relocations():
        offsets.append((off, type_num, sym_name))
        if sym_name:
            by_symbol[sym_name].append(off)

    # ---- reloc-at：段首/段尾/中间/随机 ----
    offsets.sort()
    picks: list[tuple[int, int, str]] = []
    if offsets:
        idxs = {0, 1, len(offsets) - 1, len(offsets) // 2, len(offsets) // 3, 2 * len(offsets) // 3}
        idxs.update(rng.randrange(len(offsets)) for _ in range(max(0, need - len(idxs))))
        picks = [offsets[i] for i in sorted(idxs)][:max(need, 8)]
    for off, type_num, sym_name in picks:
        result = dah_elf.reloc_at(blob, hex(off))
        compared += 3
        if not result.get("ok"):
            bad += 1
            detail.append(f"reloc_at({off:#x}) 失败：{result.get('error')}")
            continue
        reloc = result.get("reloc")
        if reloc is None:
            bad += 1
            detail.append(f"reloc_at({off:#x})：DAH 返回『该地址没有重定位』，pyelftools 有（{sym_name or '无符号'}）")
            continue
        if reloc.get("type_num") != type_num:
            bad += 1
            detail.append(
                f"reloc_at({off:#x}) 类型：DAH={reloc.get('type')}({reloc.get('type_num')}) "
                f"pyelftools={oracle.reloc_type_name(type_num)}({type_num})"
            )
        if (reloc.get("symbol") or "") != sym_name:
            bad += 1
            detail.append(f"reloc_at({off:#x}) 符号：DAH={reloc.get('symbol')!r} pyelftools={sym_name!r}")
        # 槽位字节：用 pyelftools 读到的同一位置复核
        slot = result.get("slot") or {}
        if slot:
            width = 8 if oracle.elf.elfclass == 64 else 4
            foff = oracle.va_to_off(off)
            compared += 1
            if foff is not None and slot.get("file_offset") != foff:
                bad += 1
                detail.append(f"reloc_at({off:#x}) slot.file_offset：DAH={fmt(slot.get('file_offset'))} 期望={fmt(foff)}")
    # 负例：不在重定位表里的 VA 必须报「没有」
    negatives = []
    for va, tag in build_va_cases(oracle, rng, 40):
        if va not in oracle_map_keys(oracle):
            negatives.append((va, tag))
        if len(negatives) >= 3:
            break
    for va, tag in negatives:
        compared += 1
        result = dah_elf.reloc_at(blob, hex(va))
        if not result.get("ok"):
            bad += 1
            detail.append(f"reloc_at({va:#x}) [{tag}] 失败：{result.get('error')}")
        elif result.get("reloc") is not None:
            bad += 1
            detail.append(f"reloc_at({va:#x}) [{tag}]：DAH 说该地址有重定位，pyelftools 没有")

    # ---- reloc-sym：挑引用最多的 12 个符号，比 VA 集合 ----
    top_symbols = sorted(by_symbol.items(), key=lambda pair: (-len(pair[1]), pair[0]))[:max(need, 10)]
    # 额外挑几个经典导入
    for classic in ("memcpy", "__cxa_finalize", "pthread_create", "__android_log_print", "malloc"):
        if classic in by_symbol and all(classic != name for name, _ in top_symbols):
            top_symbols.append((classic, by_symbol[classic]))
    for sym_name, vas in top_symbols[:max(need, 10) + 5]:
        result = dah_elf.reloc_targets(blob, sym_name, limit=0)
        compared += 2
        if not result.get("ok"):
            bad += 1
            detail.append(f"reloc_targets({sym_name!r}) 失败：{result.get('error')}")
            continue
        if int(result.get("count") or 0) != len(vas):
            bad += 1
            detail.append(f"reloc_targets({sym_name!r}) count：DAH={result.get('count')} pyelftools={len(vas)}")
        have = sorted({int(row["offset_va"]) for row in (result.get("targets") or [])})
        want = sorted(set(vas))
        if have != want:
            bad += 1
            only_dah = sorted(set(have) - set(want))[:4]
            only_pt = sorted(set(want) - set(have))[:4]
            detail.append(
                f"reloc_targets({sym_name!r}) VA 集合不一致：DAH {len(have)} 个 / pyelftools {len(want)} 个；"
                f"仅 DAH={[hex(x) for x in only_dah]} 仅 pyelftools={[hex(x) for x in only_pt]}"
            )
    note = f"reloc-at {len(picks)} 个真实地址 + {len(negatives)} 个负例；reloc-sym {len(top_symbols[:max(need, 10) + 5])} 个符号的 VA 集合"
    return Result(7, "elf-reloc-at / elf-reloc-sym", bad == 0, compared, bad, detail, note)


_ORACLE_MAP_CACHE: dict[int, set[int]] = {}


def oracle_map_keys(oracle: Oracle) -> set[int]:
    """当前 oracle 的重定位 r_offset 集合（按文件路径缓存，别用 id：对象释放后 id 会复用）。"""
    key = str(oracle.path)
    if key not in _ORACLE_MAP_CACHE:
        _ORACLE_MAP_CACHE[key] = {off for off, _t, _s, _sec, _r in oracle.iter_relocations()}
    return _ORACLE_MAP_CACHE[key]


# ---------------------------------------------------------------------------
# 检查 8：elf-func 函数区间
# ---------------------------------------------------------------------------
def check_func(oracle: Oracle, blob: bytes, path: Path, rng: random.Random, need: int = 14) -> Result:
    candidates = []
    for table, index, sym in oracle.iter_symbols():
        if sym["st_info"]["type"] == "STT_FUNC" and sym["st_value"] and sym["st_size"]:
            candidates.append((table, index, sym))
    rng.shuffle(candidates)
    picks = candidates[:max(need, 10)]
    detail: list[str] = []
    bad = 0
    compared = 0
    data_len = len(blob)
    for table, index, sym in picks:
        result = dah_elf.read_func(blob, sym.name)
        compared += 4
        if not result.get("ok"):
            bad += 1
            detail.append(f"read_func({sym.name!r}) 失败：{result.get('error')}")
            continue
        expect_off = oracle.va_to_off(sym["st_value"])
        if result.get("va") != sym["st_value"]:
            bad += 1
            detail.append(f"{sym.name} va：DAH={fmt(result.get('va'))} pyelftools={fmt(sym['st_value'])}")
        if result.get("file_offset") != expect_off:
            bad += 1
            detail.append(f"{sym.name} file_offset：DAH={fmt(result.get('file_offset'))} 期望={fmt(expect_off)}")
        if int(result.get("size_declared") or 0) != sym["st_size"]:
            bad += 1
            detail.append(f"{sym.name} size_declared：DAH={result.get('size_declared')} pyelftools={sym['st_size']}")
        # 区间 [start, end)：hex 长度必须等于 min(size, 文件剩余)
        expect_len = min(sym["st_size"], data_len - expect_off) if expect_off is not None else 0
        have_len = len(result.get("hex") or "") // 2
        if have_len != expect_len:
            bad += 1
            detail.append(f"{sym.name} 区间长度：DAH={have_len} 期望={expect_len}（size={sym['st_size']}）")
        # 字节内容必须真是文件里的那段
        if expect_off is not None and have_len:
            if bytes.fromhex(result["hex"]) != blob[expect_off:expect_off + have_len]:
                bad += 1
                detail.append(f"{sym.name} 字节内容与文件不符（偏移 {expect_off:#x}）")
    note = f"{len(picks)} 个已定义 FUNC 符号，比 va/file_offset/size/区间长度/字节内容"
    return Result(8, "elf-func 函数区间", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 9：健壮性
# ---------------------------------------------------------------------------
def check_robustness(oracle: Oracle, blob: bytes, path: Path) -> Result:
    detail: list[str] = []
    bad = 0
    compared = 0
    cases: dict[str, bytes] = {
        "纯文本": b"hello, this is not an ELF file at all\n" * 3,
        "PNG 头": b"\x89PNG\r\n\x1a\n" + bytes(range(64)),
        "空文件": b"",
        "只有 magic": b"\x7fELF",
        "头部截断(40B)": blob[:40],
        "头部完整(52B,ELF64需64)": blob[:52],
        "节表越界": blob[:0x200],
        "非法 EI_CLASS": blob[:4] + b"\x07" + blob[5:],
        "非法 EI_DATA": blob[:5] + b"\x09" + blob[6:],
        "e_shoff 指向文件尾之外": None,  # 下面构造
        "e_phoff 指向文件尾之外": None,
        "e_shnum=0xFFFF": None,
    }
    if len(blob) >= 0x40:
        out_of_range = bytearray(blob[:0x1000])
        if oracle.elf.elfclass == 64:
            out_of_range[40:48] = (0x7FFFFFFFFFF0).to_bytes(8, "little")
            out_of_range[32:40] = (0x7FFFFFFFFFF0).to_bytes(8, "little")
            out_of_range[60:62] = (0xFFFF).to_bytes(2, "little")
        cases["e_shoff 指向文件尾之外"] = bytes(out_of_range)
        cases["e_phoff 指向文件尾之外"] = bytes(out_of_range)
        cases["e_shnum=0xFFFF"] = bytes(out_of_range)

    apis: tuple[tuple[str, Callable[[bytes], Any]], ...] = (
        ("info", lambda b: dah_elf.info(b)),
        ("sections", lambda b: dah_elf.sections(b)),
        ("symbols", lambda b: dah_elf.symbols(b)),
        ("resolve", lambda b: dah_elf.resolve(b, "0x1000")),
        ("read_func", lambda b: dah_elf.read_func(b, "main")),
        ("relocations", lambda b: dah_elf.relocations(b, limit=10)),
        ("reloc_summary", lambda b: dah_elf.reloc_summary(b)),
        ("reloc_at", lambda b: dah_elf.reloc_at(b, "0x1000")),
        ("reloc_targets", lambda b: dah_elf.reloc_targets(b, "memcpy")),
    )
    for label, payload in cases.items():
        if payload is None or payload == b"":
            pass
        for api_name, fn in apis:
            compared += 1
            try:
                result = fn(payload)
            except dah_elf.ElfError:
                continue  # 明确异常：可接受
            except Exception as exc:  # noqa: BLE001 - 这正是要抓的「崩」
                bad += 1
                detail.append(
                    f"{label} / {api_name}：抛出未包装异常 {type(exc).__name__}: {exc}"
                )
                continue
            if isinstance(result, dict) and result.get("ok") is True:
                # 输入根本不是 ELF（或已截断）却返回成功 = 假结果
                bad += 1
                detail.append(
                    f"{label} / {api_name}：返回 ok=True（结论={str(result.get('summary') or result.get('conclusion') or '')[:60]!r}）"
                )
            elif isinstance(result, list) and result:
                bad += 1
                detail.append(f"{label} / {api_name}：返回了 {len(result)} 条『结果』而不是失败")
    # 正常文件必须仍然成功（防止过度收紧）
    compared += 1
    if not dah_elf.info(blob).get("ok"):
        bad += 1
        detail.append("正常 ELF 被误判为失败（过度收紧）")
    # 路径入口 vs bytes 入口一致性
    compared += 1
    by_path = dah_elf.info(path)
    by_bytes = dah_elf.info(blob)
    for key in ("format", "machine", "entry", "counts"):
        if by_path.get(key) != by_bytes.get(key):
            bad += 1
            detail.append(f"路径入口与 bytes 入口不一致：{key} {by_path.get(key)!r} vs {by_bytes.get(key)!r}")
    note = f"{len(cases)} 种坏输入 × {len(apis)} 个入口 = {compared - 2} 次调用"
    return Result(9, "健壮性（非 ELF / 截断 / 越界表偏移）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 端到端：走 toolgroup.dispatch，证明用户看到的 elf-* 子命令没接线错误
# ---------------------------------------------------------------------------
def check_dispatch(oracle: Oracle, blob: bytes, path: Path, rng: random.Random) -> Result:
    detail: list[str] = []
    bad = 0
    compared = 0
    try:
        from dah import toolgroup
    except Exception as exc:  # noqa: BLE001
        return Result(10, "toolgroup.dispatch 端到端", False, 0, 1, [f"import toolgroup 失败：{exc}"])

    def call(**params: Any) -> str:
        args = {"action": "decode", "params": {"path": str(path), **params}}
        return str(toolgroup.dispatch(args))

    # elf-va
    for va, tag in build_va_cases(oracle, rng, 30)[:8]:
        compared += 1
        text = call(sub="elf-va", addr=hex(va))
        want = oracle.va_to_off(va)
        match = re.search(r"→ 文件偏移 0x([0-9a-f]+)", text)
        if want is None:
            if match:
                bad += 1
                detail.append(f"dispatch elf-va {va:#x} [{tag}]：DAH 给出 0x{int(match.group(1), 16):x}，期望不可映射")
        else:
            if not match:
                bad += 1
                detail.append(f"dispatch elf-va {va:#x} [{tag}]：输出里没有换算结果（{text.splitlines()[1][:60]!r}）")
            elif int(match.group(1), 16) != want:
                bad += 1
                detail.append(
                    f"dispatch elf-va {va:#x} [{tag}]：DAH=0x{int(match.group(1), 16):x} pyelftools=0x{want:x}"
                )
    # elf-sections：条数
    text = call(sub="elf-sections", limit=60)
    compared += 1
    m = re.search(r"结论：(\d+) 个节", text)
    if not m or int(m.group(1)) != len(oracle.sections):
        bad += 1
        detail.append(f"dispatch elf-sections：{text.splitlines()[:3]}")
    # elf-reloc-at
    offsets = sorted({off for off, _t, _s, _sec, _r in oracle.iter_relocations()})
    for off in (offsets[len(offsets) // 2] if offsets else 0, offsets[-1] if offsets else 0):
        compared += 1
        text = call(sub="elf-reloc-at", addr=hex(off))
        if "该地址没有重定位" in text:
            bad += 1
            detail.append(f"dispatch elf-reloc-at {off:#x}：DAH 说没有，pyelftools 有")
    # elf-reloc：总量
    text = call(sub="elf-reloc", limit=5)
    compared += 1
    total_oracle = len(oracle_map_keys(oracle))
    m = re.search(r"共 (\d+) 条", text)
    if not m or int(m.group(1)) != total_oracle:
        bad += 1
        detail.append(f"dispatch elf-reloc：DAH={m.group(1) if m else '?'} pyelftools={total_oracle}")
    # elf-func
    funcs = [sym for _t, _i, sym in oracle.iter_symbols()
             if sym["st_info"]["type"] == "STT_FUNC" and sym["st_value"] and sym["st_size"]]
    for sym in funcs[:3]:
        compared += 1
        text = call(sub="elf-func", symbol=sym.name)
        if f"va=0x{sym['st_value']:x}" not in text:
            bad += 1
            detail.append(f"dispatch elf-func {sym.name}：输出里没有 va=0x{sym['st_value']:x}")
    # 坏输入：必须 ok=false
    bad_buf = HARNESS / "data" / "tmp" / "not_an_elf.bin"
    bad_buf.write_bytes(b"NOT AN ELF" * 8)
    compared += 1
    text = str(toolgroup.dispatch({"action": "decode", "params": {"sub": "elf", "path": str(bad_buf)}}))
    if "fail" not in text.splitlines()[0]:
        bad += 1
        detail.append(f"dispatch elf 对非 ELF 文件未报失败：{text.splitlines()[0]!r}")
    note = "8 个 elf-va + sections/reloc/reloc-at/func 子命令 + 非 ELF 失败路径"
    return Result(10, "toolgroup.dispatch 端到端（elf-va/sections/reloc/reloc-at/func）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 检查 11：DAH 的类型名表 vs pyelftools 枚举表（抓「样本里没有的节」上的错映射）
# ---------------------------------------------------------------------------
def check_name_tables(oracle: Oracle, blob: bytes, path: Path) -> Result:
    detail: list[str] = []
    bad = 0
    compared = 0
    machine = oracle.machine_num

    def rev(table: dict[str, int]) -> dict[int, str]:
        out: dict[int, str] = {}
        for name, number in table.items():
            out.setdefault(number, name)
        return out

    # ---- SHT_NAMES ----
    sht_want = rev(SH_TYPE_BY_MACHINE.get(machine) or {})
    sht_want.update({num: name for num, name in rev(SH_TYPE_BASE).items() if num not in sht_want})
    for number, dah_name in sorted(dah_elf.SHT_NAMES.items()):
        want = sht_want.get(number)
        if want is None:
            continue
        compared += 1
        if not equate(dah_name, want, "SHT", number):
            bad += 1
            detail.append(f"SHT_NAMES[0x{number:x}]：DAH={dah_name!r} pyelftools={want!r}")
    missing_sht = [
        f"{name}(0x{number:x})"
        for number, name in sorted(sht_want.items())
        if number not in dah_elf.SHT_NAMES and number >= 0x60000000
    ]
    # DAH 表里存在、但 pyelftools 的节类型表里根本没有这个编号 → 可疑的「自造条目」
    invented = [
        f"0x{number:x}={name!r}"
        for number, name in sorted(dah_elf.SHT_NAMES.items())
        if number not in sht_want and number >= 0x60000000
    ]

    # ---- PT_NAMES ----
    pt_want = rev(_clean(getattr(_pt_enums, "ENUM_P_TYPE_AARCH64" if machine == 183 else "ENUM_P_TYPE_BASE", {})))
    pt_want.update({num: name for num, name in rev(P_TYPE_NUM).items() if num not in pt_want})
    for number, dah_name in sorted(dah_elf.PT_NAMES.items()):
        want = pt_want.get(number)
        if want is None:
            continue
        compared += 1
        if not equate(dah_name, want, "PT", number):
            bad += 1
            detail.append(f"PT_NAMES[0x{number:x}]：DAH={dah_name!r} pyelftools={want!r}")

    # ---- DT_NAMES ----
    dt_want = rev(_clean(getattr(_pt_enums, "ENUM_D_TAG_COMMON", {})))
    for _attr in ("ENUM_D_TAG_AARCH64", "ENUM_D_TAG"):
        dt_want.update({num: name for num, name in rev(_clean(getattr(_pt_enums, _attr, {}))).items()})
    for number, dah_name in sorted(dah_elf.DT_NAMES.items()):
        want = dt_want.get(number)
        if want is None:
            continue
        compared += 1
        if not equate(dah_name, want, "DT", number):
            bad += 1
            detail.append(f"DT_NAMES[0x{number:x}]：DAH={dah_name!r} pyelftools={want!r}")

    # ---- 重定位类型名表 ----
    entry = dah_elf.RELOC_TYPES.get(machine)
    missing_reloc = 0
    if entry is not None:
        prefix, table = entry
        want_reloc = dict(RELOC_NAME_BY_MACHINE.get(machine) or {})
        # 仲裁器已知偏差：按 ABI 值覆盖
        overridden = []
        if machine == 183:
            for number, abi_name in PYELFTOOLS_AARCH64_RELOC_FIX.items():
                if want_reloc.get(number) != abi_name:
                    overridden.append(f"{number}: pyelftools={want_reloc.get(number)!r} → ABI={abi_name!r}")
                    want_reloc[number] = abi_name
        for number, (suffix, _cls) in sorted(table.items()):
            want = want_reloc.get(number)
            if want is None:
                continue
            compared += 1
            dah_name = f"R_{prefix}_{suffix}"
            if not equate(dah_name, want, f"RELOC:{prefix}", number):
                bad += 1
                detail.append(
                    f"RELOC_TYPES[{machine}][{number}]：DAH={dah_name!r} pyelftools={want!r}"
                    " → 编号映射错位，ref/readelf 会把这条重定位叫成别的类型"
                )
        missing_reloc = len([n for n in want_reloc if n not in table])
        if overridden:
            detail.append("（仲裁器偏差已按 ABI 覆盖：" + "；".join(overridden) + "）")
    note = (
        f"SHT {len(dah_elf.SHT_NAMES)} 条 / PT {len(dah_elf.PT_NAMES)} 条 / "
        f"DT {len(dah_elf.DT_NAMES)} 条 / RELOC {len(entry[1]) if entry else 0} 条逐条对账"
        + (f"；SHT 缺条目 {len(missing_sht)} 个：{', '.join(missing_sht[:8])}" if missing_sht else "")
        + (f"；SHT 可疑自造编号：{', '.join(invented)}" if invented else "")
        + (f"；RELOC 缺 {missing_reloc} 个 pyelftools 已知类型" if missing_reloc else "")
    )
    return Result(11, "类型名表对账（SHT/PT/DT/RELOC 编号→名字）", bad == 0, compared, bad, detail, note)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
DEFAULT_FILES = [
    Path(r"<repo-root>\data\tmp\so\libfolia_node_bridge.so"),
    Path(r"<repo-root>\data\tmp\so\libc++_shared.so"),
    Path(r"<sample-apk-dir>\lib_mod13\libil2cpp.so"),
]

CHECK_ORDER = {
    1: "ELF 头",
    2: "节表",
    3: "程序头",
    4: "VA 换算",
    5: "符号表",
    6: "重定位",
    7: "reloc-at/sym",
    8: "elf-func",
    9: "健壮性",
    10: "dispatch 端到端",
    11: "类型名表",
    12: "readelf 仲裁",
}


def run_file(path: Path, only: set[int] | None, rng: random.Random) -> list[Result]:
    print("=" * 100, flush=True)
    print(f"文件：{path}（{path.stat().st_size:,} 字节）", flush=True)
    blob = path.read_bytes()
    oracle = Oracle(path)
    results: list[Result] = []
    t_file = time.time()
    try:
        plan = [
            (1, lambda: check_header(oracle, blob, path)),
            (2, lambda: check_sections(oracle, blob, path)),
            (3, lambda: check_segments(oracle, blob, path)),
            (4, lambda: check_va(oracle, blob, path, rng, need=240)),
            (5, lambda: check_symbols(oracle, blob, path, rng)),
            (6, lambda: check_relocations(oracle, blob, path, rng)),
            (7, lambda: check_reloc_lookup(oracle, blob, path, rng)),
            (8, lambda: check_func(oracle, blob, path, rng)),
            (9, lambda: check_robustness(oracle, blob, path)),
            (10, lambda: check_dispatch(oracle, blob, path, rng)),
            (11, lambda: check_name_tables(oracle, blob, path)),
        ]
        for seq, fn in plan:
            if only and seq not in only:
                continue
            try:
                results.append(emit(fn()))
            except Exception as exc:  # noqa: BLE001 - 检查本身炸了要暴露出来
                results.append(emit(Result(
                    seq, CHECK_ORDER.get(seq, str(seq)), False, 0, 1,
                    [f"检查本身抛异常：{type(exc).__name__}: {exc}"] + traceback.format_exc().splitlines()[-6:],
                )))
    finally:
        oracle.close()
    print(f"-- 本文件耗时 {time.time() - t_file:.1f}s", flush=True)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="用 pyelftools 仲裁 DAH 的 ELF 解析")
    parser.add_argument("--files", nargs="*", default=None, help="要测的 .so 路径")
    parser.add_argument("--quick", action="store_true", help="只测第一个（小）文件")
    parser.add_argument("--only", default="", help="只跑指定编号的检查，逗号分隔，如 4,6")
    parser.add_argument("--no-synthetic", action="store_true",
                        help="不生成/不测合成 ELF（32 位、SHT_REL、大端三个维度靠它覆盖）")
    parser.add_argument("--seed", type=int, default=20261122)
    args = parser.parse_args()

    files = [Path(item) for item in (args.files or [])] or list(DEFAULT_FILES)
    if args.quick:
        files = files[:1]
    files = [item for item in files if item.exists()]
    if not args.no_synthetic and not args.files:
        files.extend(make_synthetic_files(HARNESS / "data" / "tmp" / "so"))
    if not files:
        print("没有可测文件", flush=True)
        return 2
    only = {int(part) for part in args.only.split(",") if part.strip().isdigit()} or None
    rng = random.Random(args.seed)

    print(f"pyelftools 仲裁基准 · elftools={getattr(__import__('elftools'), '__version__', '?')}", flush=True)
    all_results: list[Result] = []
    t0 = time.time()
    scratch = HARNESS / "data" / "tmp" / "elf_probe"
    scratch.mkdir(parents=True, exist_ok=True)
    if not only or 12 in only:
        all_results.append(emit(check_readelf_names(scratch)))
    for path in files:
        all_results.extend(run_file(path, only, rng))

    print("=" * 100, flush=True)
    print("汇总", flush=True)
    fails = [item for item in all_results if not item.ok]
    total_compared = sum(item.compared for item in all_results)
    total_bad = sum(item.mismatched for item in all_results)
    print(f"  检查项 {len(all_results)} 个，PASS {len(all_results) - len(fails)}，FAIL {len(fails)}", flush=True)
    print(f"  累计比对 {total_compared:,} 项，不一致 {total_bad:,} 项", flush=True)
    if fails:
        print("  失败清单：", flush=True)
        for item in fails:
            print(f"    - {item.seq}. {item.title}（不一致 {item.mismatched}/{item.compared}）", flush=True)
    print(f"  总耗时 {time.time() - t0:.1f}s", flush=True)
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
