"""dah/apk/dex.py —— `classes*.dex` 结构索引（类/方法/字段/签名，不是反编译）。

## 为什么需要它

`dah/apk/zip.py` 只能把 `classes.dex` 当二进制 blob 读出来。但真实改包场景里最先要回答的是：

- 这个 APK 有几个 dex、里面有哪些类？
- `GatchaManager` 有哪些方法？每个方法的签名和**代码在文件里的偏移**是多少？
- 某个字符串出现在哪个类/方法附近？

有了类/方法索引，才能把「改 smali / 定位那段代码」变成可执行步骤；没有它，只能靠 d2j-dex2jar
或 baksmali 这类外部工具（本机没装）。**本模块不做反编译**：不还原字节码语义，
只解析 DEX 结构表（string/type/proto/method/class_def + class_data）。

## 结构（Dalvik Executable format）

    header(0x70)  → string_ids[] type_ids[] proto_ids[] field_ids[] method_ids[] class_defs[]
    string_data_item: uleb128 utf16_size + MUTF-8 + NUL
    class_data_item:  uleb128 四个计数 + encoded_field[] + encoded_method[]
    code_item:        registers/ins/outs/tries/debug_info/insns[]

## 诚实边界

- **不反汇编、不还原控制流**：只给结构（名字/签名/偏移），字节码内容要看 hex 或外部 smali 工具；
- MUTF-8 里的孤立代理对会被替换成 U+FFFD（不抛异常，但会失真）；
- 只认 `dex\n035/037/038/039`；compact dex（`cdex`）与 odex/vdex 结构不同，明确报不支持；
- 不做校验和验证（adler32/sha1 只在摘要里报出来，供比对用）；
- 单个 dex 上限 64MB（超过只报摘要）。

## 交叉引用（xref）

`find_string_refs` / `find_callers` / `method_insns` 在结构索引之上做**最小字节码遍历**：
按 `INSN_UNITS` 表逐条跳过 16 位指令单元（10x/11n/12x/21s/21c/31i/31c/22x/22c/32x/35c/3rc/51l/45cc/4rcc…），
只识别 `const-string(/jumbo)`、`invoke-*`（含 range/polymorphic）、`iget/iput/sget/sput` 与若干类型常量，
回答「这个字符串/这个方法被谁引用」。**不反汇编语义**：不求值、不还原控制流、不展开 try/catch；
所有 `insn_offset` 都是 insns 数组内的 **16 位单元下标**（不是文件字节偏移）。

xref 的诚实边界：

- 0xe3~0xf9（ODEX 优化指令区）按 1 单元保守跳过，mnemonic 显示 `0xNN`；
- `nop` 的高字节为 01/02/03 时是 switch/array payload，按结构整段跳过；
- `code_item` 结构异常的方法跳过并在 `note` 里报数量，不影响其他方法；
- `source` 只收 bytes（不读路径）；cdex/odex/vdex/截断一律 `{"ok": False, "error": ...}`。
"""

from __future__ import annotations

import hashlib
import struct
import zlib
from collections.abc import Iterator
from typing import Any

#: 支持的 DEX magic（\x00 结尾那一版）
DEX_MAGICS = (b"dex\n035\x00", b"dex\n036\x00", b"dex\n037\x00", b"dex\n038\x00", b"dex\n039\x00")
ENDIAN_CONSTANT = 0x12345678
NO_INDEX = 0xFFFFFFFF
MAX_DEX_BYTES = 64 * 1024 * 1024

#: 每条指令占用的 16 位单元数（下标 = opcode，0x00~0xFF）。
#: 没有这张表就走不到下一条指令：31i/51l/35c 这类多单元指令一旦漏跳，后面所有偏移全错。
#: 数据来自 Dalvik 指令格式表（10x/11n/12x/21s/21c/31i/31c/22x/22c/22s/22b/23x/32x/35c/3rc/51l/45cc/4rcc…）。
#: **保守边界**：0xe3~0xf9 是 ODEX 优化指令区（标准 DEX 里未使用），按 1 单元处理；
#: `nop` 高字节为 01/02/03 时其实是 switch/array payload，由 `_payload_units` 按结构整段跳过。
INSN_UNITS: bytes = bytes((
    # 0x00-0x0f：nop / move / move-wide / move-object
    1, 1, 2, 3, 1, 2, 3, 1, 2, 3, 1, 1, 1, 1, 1, 1,
    # 0x10-0x1f：return / const / const-string / monitor / check-cast
    1, 1, 1, 2, 3, 2, 2, 3, 5, 2, 2, 3, 2, 1, 1, 2,
    # 0x20-0x2f：instance/new / fill-array / goto / switch / cmp
    2, 1, 2, 2, 3, 3, 3, 1, 1, 2, 3, 3, 3, 2, 2, 2,
    # 0x30-0x3f：cmp / if-* / 未使用
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1,
    # 0x40-0x4f：未使用 + aget（23x）
    1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    # 0x50-0x5f：aput / iget / iput（22c）
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    # 0x60-0x6f：sget/sput（21c）+ invoke（35c）
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 3, 3,
    # 0x70-0x7f：invoke（35c/3rc）+ 一元运算（12x）
    3, 3, 3, 1, 3, 3, 3, 3, 3, 1, 1, 1, 1, 1, 1, 1,
    # 0x80-0x8f：一元运算（12x）
    1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
    # 0x90-0x9f：二元运算（23x）
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    # 0xa0-0xaf：二元运算（23x）
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    # 0xb0-0xbf：二元运算 /2addr（12x）
    1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
    # 0xc0-0xcf：二元运算 /2addr（12x）
    1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
    # 0xd0-0xdf：lit16（22s）/ lit8（22b）
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    # 0xe0-0xef：lit8 尾 + ODEX 优化区（按 1 单元保守处理）
    2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
    # 0xf0-0xff：ODEX 优化区 + invoke-polymorphic / invoke-custom / 方法句柄
    1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 4, 4, 3, 3, 2, 2,
))

#: opcode → 常见助记符；缺省（未使用/ODEX 优化区）由 `_mnemonic` 输出 `0xNN`。
_MNEMONICS: dict[int, str] = {
    # nop / move / move-result / return
    0x00: "nop", 0x01: "move", 0x02: "move/from16", 0x03: "move/16",
    0x04: "move-wide", 0x05: "move-wide/from16", 0x06: "move-wide/16",
    0x07: "move-object", 0x08: "move-object/from16", 0x09: "move-object/16",
    0x0A: "move-result", 0x0B: "move-result-wide", 0x0C: "move-result-object",
    0x0D: "move-exception", 0x0E: "return-void", 0x0F: "return",
    0x10: "return-wide", 0x11: "return-object",
    # const 家族
    0x12: "const/4", 0x13: "const/16", 0x14: "const", 0x15: "const/high16",
    0x16: "const-wide/16", 0x17: "const-wide/32", 0x18: "const-wide",
    0x19: "const-wide/high16", 0x1A: "const-string", 0x1B: "const-string/jumbo",
    0x1C: "const-class",
    # 监视器 / 类型检查
    0x1D: "monitor-enter", 0x1E: "monitor-exit", 0x1F: "check-cast",
    # 对象 / 数组 / 跳转 / 比较
    0x20: "instance-of", 0x21: "array-length", 0x22: "new-instance",
    0x23: "new-array", 0x24: "filled-new-array", 0x25: "filled-new-array/range",
    0x26: "fill-array-data", 0x27: "throw", 0x28: "goto", 0x29: "goto/16",
    0x2A: "goto/32", 0x2B: "packed-switch", 0x2C: "sparse-switch",
    0x2D: "cmpl-float", 0x2E: "cmpg-float", 0x2F: "cmpl-double",
    0x30: "cmpg-double", 0x31: "cmp-long",
    # if
    0x32: "if-eq", 0x33: "if-ne", 0x34: "if-lt", 0x35: "if-ge",
    0x36: "if-gt", 0x37: "if-le", 0x38: "if-eqz", 0x39: "if-nez",
    0x3A: "if-ltz", 0x3B: "if-gez", 0x3C: "if-gtz", 0x3D: "if-lez",
    # 数组读写（23x）
    0x44: "aget", 0x45: "aget-wide", 0x46: "aget-object", 0x47: "aget-boolean",
    0x48: "aget-byte", 0x49: "aget-char", 0x4A: "aget-short",
    0x4B: "aput", 0x4C: "aput-wide", 0x4D: "aput-object", 0x4E: "aput-boolean",
    0x4F: "aput-byte", 0x50: "aput-char", 0x51: "aput-short",
    # 实例字段（22c）
    0x52: "iget", 0x53: "iget-wide", 0x54: "iget-object", 0x55: "iget-boolean",
    0x56: "iget-byte", 0x57: "iget-char", 0x58: "iget-short",
    0x59: "iput", 0x5A: "iput-wide", 0x5B: "iput-object", 0x5C: "iput-boolean",
    0x5D: "iput-byte", 0x5E: "iput-char", 0x5F: "iput-short",
    # 静态字段（21c）
    0x60: "sget", 0x61: "sget-wide", 0x62: "sget-object", 0x63: "sget-boolean",
    0x64: "sget-byte", 0x65: "sget-char", 0x66: "sget-short",
    0x67: "sput", 0x68: "sput-wide", 0x69: "sput-object", 0x6A: "sput-boolean",
    0x6B: "sput-byte", 0x6C: "sput-char", 0x6D: "sput-short",
    # 调用
    0x6E: "invoke-virtual", 0x6F: "invoke-super", 0x70: "invoke-direct",
    0x71: "invoke-static", 0x72: "invoke-interface",
    0x74: "invoke-virtual/range", 0x75: "invoke-super/range",
    0x76: "invoke-direct/range", 0x77: "invoke-static/range",
    0x78: "invoke-interface/range",
    # 一元 / 二元运算
    0x7B: "neg-int", 0x7C: "not-int", 0x7D: "neg-long", 0x7E: "not-long",
    0x7F: "neg-float", 0x80: "neg-double", 0x81: "int-to-long",
    0x82: "int-to-float", 0x83: "int-to-double", 0x84: "long-to-int",
    0x85: "long-to-float", 0x86: "long-to-double", 0x87: "float-to-int",
    0x88: "float-to-long", 0x89: "float-to-double", 0x8A: "double-to-int",
    0x8B: "double-to-long", 0x8C: "double-to-float", 0x8D: "int-to-byte",
    0x8E: "int-to-char", 0x8F: "int-to-short",
    0x90: "add-int", 0x91: "sub-int", 0x92: "mul-int", 0x93: "div-int",
    0x94: "rem-int", 0x95: "and-int", 0x96: "or-int", 0x97: "xor-int",
    0x98: "shl-int", 0x99: "shr-int", 0x9A: "ushr-int",
    0x9B: "add-long", 0x9C: "sub-long", 0x9D: "mul-long", 0x9E: "div-long",
    0x9F: "rem-long", 0xA0: "and-long", 0xA1: "or-long", 0xA2: "xor-long",
    0xA3: "shl-long", 0xA4: "shr-long", 0xA5: "ushr-long",
    0xA6: "add-float", 0xA7: "sub-float", 0xA8: "mul-float", 0xA9: "div-float",
    0xAA: "rem-float", 0xAB: "add-double", 0xAC: "sub-double",
    0xAD: "mul-double", 0xAE: "div-double", 0xAF: "rem-double",
    0xB0: "add-int/2addr", 0xB1: "sub-int/2addr", 0xB2: "mul-int/2addr",
    0xB3: "div-int/2addr", 0xB4: "rem-int/2addr", 0xB5: "and-int/2addr",
    0xB6: "or-int/2addr", 0xB7: "xor-int/2addr", 0xB8: "shl-int/2addr",
    0xB9: "shr-int/2addr", 0xBA: "ushr-int/2addr", 0xBB: "add-long/2addr",
    0xBC: "sub-long/2addr", 0xBD: "mul-long/2addr", 0xBE: "div-long/2addr",
    0xBF: "rem-long/2addr", 0xC0: "and-long/2addr", 0xC1: "or-long/2addr",
    0xC2: "xor-long/2addr", 0xC3: "shl-long/2addr", 0xC4: "shr-long/2addr",
    0xC5: "ushr-long/2addr", 0xC6: "add-float/2addr", 0xC7: "sub-float/2addr",
    0xC8: "mul-float/2addr", 0xC9: "div-float/2addr", 0xCA: "rem-float/2addr",
    0xCB: "add-double/2addr", 0xCC: "sub-double/2addr", 0xCD: "mul-double/2addr",
    0xCE: "div-double/2addr", 0xCF: "rem-double/2addr",
    0xD0: "add-int/lit16", 0xD1: "rsub-int", 0xD2: "mul-int/lit16",
    0xD3: "div-int/lit16", 0xD4: "rem-int/lit16", 0xD5: "and-int/lit16",
    0xD6: "or-int/lit16", 0xD7: "xor-int/lit16", 0xD8: "add-int/lit8",
    0xD9: "rsub-int/lit8", 0xDA: "mul-int/lit8", 0xDB: "div-int/lit8",
    0xDC: "rem-int/lit8", 0xDD: "and-int/lit8", 0xDE: "or-int/lit8",
    0xDF: "xor-int/lit8", 0xE0: "shl-int/lit8", 0xE1: "shr-int/lit8",
    0xE2: "ushr-int/lit8",
    # DEX 038+ 新增
    0xFA: "invoke-polymorphic", 0xFB: "invoke-polymorphic/range",
    0xFC: "invoke-custom", 0xFD: "invoke-custom/range",
    0xFE: "const-method-handle", 0xFF: "const-method-type",
}

#: `nop` 高字节为这些值时是数据 payload（不是指令），长度按结构算。
_PAYLOAD_NAMES: dict[int, str] = {
    0x01: "packed-switch-payload",
    0x02: "sparse-switch-payload",
    0x03: "fill-array-data-payload",
}

#: opcode → (引用类型, 操作数相对指令起点的单元偏移, 占用单元数)。
#: 引用类型：string / type / field / method / proto / call_site / method_handle。
#:
#: **关键易错点**：35c 的布局是 `A|G|op  BBBB  F|E|D|C`——**常量池索引在第 1 个单元**，
#: 寄存器表反而在第 2 个单元（3rc 的 `AA|op BBBB CCCC` 也是这样）。把 35c 当成
#: 「寄存器在前、索引在后」会解析出一堆语义上不可能的调用（实测真实样本里
#: `invoke-super` 会指向 `Log;->w`、还出现越界 `method#545`），所以这里统一用 unit1。
_REF_OPERANDS: dict[int, tuple[str, int, int]] = {
    0x1A: ("string", 1, 1),   # const-string (21c)
    0x1B: ("string", 1, 2),   # const-string/jumbo (31c)
    0x1C: ("type", 1, 1),     # const-class (21c)
    0x1F: ("type", 1, 1),     # check-cast (21c)
    0x20: ("type", 1, 1),     # instance-of (22c)
    0x22: ("type", 1, 1),     # new-instance (21c)
    0x23: ("type", 1, 1),     # new-array (22c)
    0x24: ("type", 1, 1),     # filled-new-array (35c)
    0x25: ("type", 1, 1),     # filled-new-array/range (3rc)
    # 0x52~0x5f iget/iput（22c）、0x60~0x6d sget/sput（21c）
    **{opcode: ("field", 1, 1) for opcode in range(0x52, 0x6E)},
    # 0x6e~0x72 invoke-*（35c）
    **{opcode: ("method", 1, 1) for opcode in range(0x6E, 0x73)},
    # 0x74~0x78 invoke-*/range（3rc）
    **{opcode: ("method", 1, 1) for opcode in range(0x74, 0x79)},
    0xFA: ("method", 1, 1),       # invoke-polymorphic (45cc)
    0xFB: ("method", 1, 1),       # invoke-polymorphic/range (4rcc)
    0xFC: ("call_site", 1, 1),    # invoke-custom：索引指向 call_site_item，不是 method_id
    0xFD: ("call_site", 1, 1),    # invoke-custom/range
    0xFE: ("method_handle", 1, 1),
    0xFF: ("proto", 1, 1),
}

#: `method_insns` 单次最多输出的指令条数（避免超大方法把输出撑爆）。
MAX_INSNS_OUT = 8000

#: 6 张 id 表的 (名字, size 键, off 键, 单条字节数)——用于截断/越界自检。
_TABLES: tuple[tuple[str, str, str, int], ...] = (
    ("string_ids", "string_ids_size", "string_ids_off", 4),
    ("type_ids", "type_ids_size", "type_ids_off", 4),
    ("proto_ids", "proto_ids_size", "proto_ids_off", 12),
    ("field_ids", "field_ids_size", "field_ids_off", 8),
    ("method_ids", "method_ids_size", "method_ids_off", 8),
    ("class_defs", "class_defs_size", "class_defs_off", 32),
)

#: 访问标志位（只列常用的）
ACCESS_FLAGS: tuple[tuple[int, str], ...] = (
    (0x0001, "public"), (0x0002, "private"), (0x0004, "protected"), (0x0008, "static"),
    (0x0010, "final"), (0x0020, "synchronized"), (0x0040, "volatile"), (0x0080, "transient"),
    (0x0100, "native"), (0x0200, "interface"), (0x0400, "abstract"), (0x0800, "strict"),
    (0x1000, "synthetic"), (0x2000, "annotation"), (0x4000, "enum"), (0x10000, "constructor"),
    (0x20000, "declared_synchronized"),
)


class DexError(ValueError):
    """不是可解析的 DEX。"""


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _uleb128(data: bytes, offset: int) -> tuple[int, int]:
    """读一个 ULEB128 → (值, 新偏移)。"""
    result = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise DexError("ULEB128 越界")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, offset
        shift += 7
        if shift > 35:
            raise DexError("ULEB128 长度异常")


def _mutf8(raw: bytes) -> str:
    """MUTF-8 → str：`\\xc0\\x80` 是 NUL，其余按 UTF-8 解（孤立代理替换成 U+FFFD）。"""
    return raw.replace(b"\xc0\x80", b"\x00").decode("utf-8", "replace")


def _access(flags: int) -> str:
    names = [name for bit, name in ACCESS_FLAGS if flags & bit]
    return " ".join(names) if names else f"0x{flags:x}"


def _descriptor_to_java(descriptor: str) -> str:
    """`Ljava/lang/String;` → `java.lang.String`；`[I` → `int[]`。"""
    if not descriptor:
        return ""
    dimensions = 0
    while descriptor.startswith("["):
        dimensions += 1
        descriptor = descriptor[1:]
    primitives = {"V": "void", "Z": "boolean", "B": "byte", "S": "short",
                  "C": "char", "I": "int", "J": "long", "F": "float", "D": "double"}
    if descriptor in primitives:
        base = primitives[descriptor]
    elif descriptor.startswith("L") and descriptor.endswith(";"):
        base = descriptor[1:-1].replace("/", ".")
    else:
        base = descriptor
    return base + "[]" * dimensions


class Dex:
    """一个 dex 文件的只读索引。构造时就解析完所有表（纯内存，无 I/O 副作用）。"""

    def __init__(self, data: bytes) -> None:
        if len(data) < 0x70:
            raise DexError(f"文件太小，不是 DEX（{len(data)} 字节）")
        if not data.startswith(b"dex\n"):
            head = data[:8]
            if head[:4] in (b"cdex", b"dey\n"):
                raise DexError("这是 compact dex / odex，结构不同，本工具不支持")
            raise DexError(f"不是 DEX（magic={head!r}）")
        if data[:8] not in DEX_MAGICS:
            raise DexError(f"未知 DEX 版本 {data[:8]!r}（支持 035~039）")
        if len(data) > MAX_DEX_BYTES:
            raise DexError(f"DEX 过大（{len(data)} 字节 > {MAX_DEX_BYTES}）")
        self.data = data
        self.version = data[4:7].decode("ascii", "replace")
        self.header = {
            "checksum": _u32(data, 8),
            "sha1": hashlib.sha1(data[32:]).hexdigest(),
            "file_size": _u32(data, 32),
            "header_size": _u32(data, 36),
            "endian_tag": _u32(data, 40),
            "string_ids_size": _u32(data, 56),
            "string_ids_off": _u32(data, 60),
            "type_ids_size": _u32(data, 64),
            "type_ids_off": _u32(data, 68),
            "proto_ids_size": _u32(data, 72),
            "proto_ids_off": _u32(data, 76),
            "field_ids_size": _u32(data, 80),
            "field_ids_off": _u32(data, 84),
            "method_ids_size": _u32(data, 88),
            "method_ids_off": _u32(data, 92),
            "class_defs_size": _u32(data, 96),
            "class_defs_off": _u32(data, 100),
        }
        if self.header["endian_tag"] != ENDIAN_CONSTANT:
            raise DexError(f"端序标记异常 0x{self.header['endian_tag']:x}（大端或损坏）")
        #: **必须先验截断，再解析任何表**。否则一个被截断的 dex 会「表读出半截、
        #: class_data 全读不出来」，`class_defs()` 只能把 method_count 记成 0 并照常返回：
        #: 实测真实样本截到 10%~99% 时 `summarize()` 全是 ok=True，method_total 从 135
        #: 掉到 0 或 81（假成功 = 数量错）。这里把「文件不完整」变成明确异常。
        declared = self.header["file_size"]
        if declared > len(data):
            raise DexError(
                f"DEX 被截断：header 声明 {declared} 字节，实际只有 {len(data)} 字节")
        self._check_tables()
        self._strings: list[str] = []
        self._load_strings()

    def _check_tables(self) -> None:
        """6 张 id 表必须整体落在文件内，否则报「表越界（被截断）」。

        这是截断自检的第二道闸：header 的 file_size 可能被人为改成截断后的长度，
        但表本身仍在原偏移上——此时 size×单位 一定会越过文件末尾。
        """
        for label, size_key, off_key, unit in _TABLES:
            size = self.header[size_key]
            if not size:
                continue
            end = self.header[off_key] + unit * size
            if end > len(self.data):
                raise DexError(
                    f"DEX 表越界（文件被截断？）：{label} 需要到 {end} 字节，"
                    f"实际只有 {len(self.data)} 字节")

    # ---- 基础表 ----
    def _load_strings(self) -> None:
        size = self.header["string_ids_size"]
        base = self.header["string_ids_off"]
        strings: list[str] = []
        for index in range(size):
            try:
                offset = _u32(self.data, base + 4 * index)
            except (struct.error, IndexError) as exc:
                raise DexError(f"string_ids[{index}] 读取越界：{exc}") from None
            if not 0 <= offset < len(self.data):
                # 偏移越界 = 文件不完整或表损坏：必须报错，不能静默给空串（否则是假结果）
                raise DexError(
                    f"string[{index}] 的 data 偏移 0x{offset:x} 超出文件长度 "
                    f"{len(self.data)}（文件被截断或表损坏）")
            try:
                _length, cursor = _uleb128(self.data, offset)
                end = self.data.index(b"\x00", cursor)
                strings.append(_mutf8(self.data[cursor:end]))
            except (DexError, ValueError):
                # 单个字符串的内容坏掉（没有结尾 NUL / 非法 ULEB）→ 记空串，不牵连整份 dex
                strings.append("")
        self._strings = strings

    def string(self, index: int) -> str:
        if 0 <= index < len(self._strings):
            return self._strings[index]
        return f"<string#{index}>"

    def type_name(self, type_index: int) -> str:
        """type_id → 原始描述符（`Ljava/lang/String;`）。"""
        if type_index == NO_INDEX:
            return ""
        try:
            string_index = _u32(self.data, self.header["type_ids_off"] + 4 * type_index)
        except struct.error:
            return ""
        return self.string(string_index)

    def type_java(self, type_index: int) -> str:
        return _descriptor_to_java(self.type_name(type_index))

    def proto_signature(self, proto_index: int) -> str:
        """proto_id → `(Ljava/lang/String;I)V` 形式签名。"""
        try:
            base = self.header["proto_ids_off"] + 12 * proto_index
            return_type = _u32(self.data, base + 4)
            parameters_off = _u32(self.data, base + 8)
        except struct.error:
            return "()"
        params: list[str] = []
        if parameters_off:
            try:
                count = _u32(self.data, parameters_off)
                for position in range(count):
                    params.append(self.type_name(_u16(self.data, parameters_off + 4 + 2 * position)))
            except struct.error:
                pass
        return "(" + "".join(params) + ")" + self.type_name(return_type)

    def proto_readable(self, proto_index: int) -> str:
        signature = self.proto_signature(proto_index)
        if not signature:
            return ""
        head, _, tail = signature.rpartition(")")
        params = [part for part in _split_descriptors(head.lstrip("(")) ]
        return "(" + ", ".join(_descriptor_to_java(item) for item in params) + ")" \
            + _descriptor_to_java(tail)

    def method_info(self, method_index: int) -> dict[str, Any]:
        """method_id → {class, name, proto, signature}。"""
        try:
            base = self.header["method_ids_off"] + 8 * method_index
            class_idx = _u16(self.data, base)
            proto_idx = _u16(self.data, base + 2)
            name_idx = _u32(self.data, base + 4)
        except struct.error:
            return {"class": "", "name": f"method#{method_index}", "proto": "", "signature": ""}
        return {
            "class": self.type_name(class_idx),
            "name": self.string(name_idx),
            "proto": self.proto_signature(proto_idx),
            "signature": self.proto_readable(proto_idx),
        }

    def field_info(self, field_index: int) -> dict[str, Any]:
        try:
            base = self.header["field_ids_off"] + 8 * field_index
            class_idx = _u16(self.data, base)
            type_idx = _u16(self.data, base + 2)
            name_idx = _u32(self.data, base + 4)
        except struct.error:
            return {"class": "", "name": "", "type": ""}
        return {"class": self.type_name(class_idx), "name": self.string(name_idx),
                "type": self.type_name(type_idx)}

    # ---- 类定义 ----
    def class_defs(self) -> list[dict[str, Any]]:
        size = self.header["class_defs_size"]
        base = self.header["class_defs_off"]
        out: list[dict[str, Any]] = []
        for index in range(size):
            try:
                cursor = base + 32 * index
                class_idx, access, superclass_idx, _interfaces_off, source_idx, _annotations_off, \
                    class_data_off, _static_values_off = struct.unpack_from("<8I", self.data, cursor)
            except struct.error:
                break
            descriptor = self.type_name(class_idx)
            methods: list[dict[str, Any]] = []
            fields: list[dict[str, Any]] = []
            class_data_error = ""
            if class_data_off:
                try:
                    methods, fields = self._read_class_data(class_data_off)
                except (DexError, struct.error, IndexError) as exc:
                    # **不能静默吞**：吞掉之后 method_count 会变成 0，调用方以为
                    # 「这个类没有方法」而不是「class_data 读不出来」（假结果）。
                    class_data_error = f"class_data@0x{class_data_off:x} 解析失败：{exc}"
            out.append({
                "dex_class": descriptor,
                "java_class": _descriptor_to_java(descriptor),
                "access": _access(access),
                "superclass": self.type_name(superclass_idx),
                "source_file": self.string(source_idx) if source_idx != NO_INDEX else "",
                "method_count": len(methods),
                "field_count": len(fields),
                "methods": methods,
                "fields": fields,
                "class_data_off": class_data_off,
                "class_data_error": class_data_error,
            })
        return out

    def _read_class_data(self, offset: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """class_data_item → (methods, fields)。方法带 code_off（可直接定位字节码）。

        **关键易错点**：`encoded_field`/`encoded_method` 里的 `*_idx_diff` 是「相对**同一个列表**
        里前一个元素」的差，而 static/instance 字段、direct/virtual 方法是**四个独立列表**，
        各自从 0 开始累积。跨列表接着累加会得到越界下标（实测 308+296=604 > method_ids 375），
        症状是「前半段方法名正常，后半段全成 `<string#...>`」。
        """
        static_fields, cursor = _uleb128(self.data, offset)
        instance_fields, cursor = _uleb128(self.data, cursor)
        direct_methods, cursor = _uleb128(self.data, cursor)
        virtual_methods, cursor = _uleb128(self.data, cursor)

        fields: list[dict[str, Any]] = []
        for count in (static_fields, instance_fields):
            field_index = 0                      # 每个字段列表独立累积
            for _ in range(count):
                diff, cursor = _uleb128(self.data, cursor)
                flags, cursor = _uleb128(self.data, cursor)
                field_index += diff
                info = self.field_info(field_index)
                fields.append({"name": info["name"], "type": info["type"],
                               "access": _access(flags), "index": field_index})

        methods: list[dict[str, Any]] = []
        for kind, count in (("direct", direct_methods), ("virtual", virtual_methods)):
            method_index = 0                     # 每个方法列表独立累积
            for _ in range(count):
                diff, cursor = _uleb128(self.data, cursor)
                flags, cursor = _uleb128(self.data, cursor)
                code_off, cursor = _uleb128(self.data, cursor)
                method_index += diff
                info = self.method_info(method_index)
                record = {
                    "name": info["name"],
                    "proto": info["proto"],
                    "signature": info["signature"],
                    "access": _access(flags),
                    "kind": kind,
                    "method_index": method_index,
                    "code_off": code_off,
                }
                if code_off:
                    try:
                        record["insns_size"] = _u32(self.data, code_off + 12)
                        record["registers_size"] = _u16(self.data, code_off)
                    except struct.error:
                        pass
                methods.append(record)
        return methods, fields

    # ---- 查询 ----
    def find(self, query: str = "", *, limit: int = 30) -> list[dict[str, Any]]:
        """按名字搜类/方法/字段（不区分大小写，匹配 descriptor 与 java 名）。"""
        needle = str(query or "").strip().lower()
        results: list[dict[str, Any]] = []
        for class_def in self.class_defs():
            class_hit = (not needle or needle in class_def["dex_class"].lower()
                         or needle in class_def["java_class"].lower())
            matched_methods = [
                method for method in class_def["methods"]
                if not needle or needle in method["name"].lower()
                or needle in class_def["java_class"].lower()
            ]
            if class_hit or matched_methods:
                results.append({
                    "class": class_def["java_class"],
                    "descriptor": class_def["dex_class"],
                    "access": class_def["access"],
                    "superclass": _descriptor_to_java(class_def["superclass"]),
                    "methods": matched_methods[:20],
                    "field_count": class_def["field_count"],
                })
            if len(results) >= limit:
                break
        return results


def _split_descriptors(text: str) -> list[str]:
    """把连续描述符 `Ljava/lang/String;I[I` 切成 ['Ljava/lang/String;', 'I', '[I']。"""
    out: list[str] = []
    cursor = 0
    while cursor < len(text):
        char = text[cursor]
        if char == "L":
            end = text.find(";", cursor)
            if end < 0:
                out.append(text[cursor:])
                break
            out.append(text[cursor:end + 1])
            cursor = end + 1
        elif char == "[":
            start = cursor
            while cursor < len(text) and text[cursor] == "[":
                cursor += 1
            if cursor < len(text) and text[cursor] == "L":
                end = text.find(";", cursor)
                end = len(text) if end < 0 else end + 1
                out.append(text[start:end])
                cursor = end
            else:
                out.append(text[start:cursor + 1])
                cursor += 1
        else:
            out.append(char)
            cursor += 1
    return [item for item in out if item]


def summarize(data: bytes) -> dict[str, Any]:
    """紧凑摘要（不列全部类，给计数与前若干个类名）。

    `broken_class_data` > 0 表示有类的 class_data 读不出来——此时 `method_total`
    一定偏少，调用方要当「结果不完整」处理，不能当成真值。
    """
    dex = Dex(data)
    header = dex.header
    classes = dex.class_defs()
    method_total = sum(item["method_count"] for item in classes)
    broken = sum(1 for item in classes if item.get("class_data_error"))
    return {
        "ok": True,
        "version": dex.version,
        "size": len(data),
        "checksum": header["checksum"],
        "sha1": header["sha1"],
        "strings": header["string_ids_size"],
        "types": header["type_ids_size"],
        "protos": header["proto_ids_size"],
        "fields": header["field_ids_size"],
        "methods": header["method_ids_size"],
        "classes": header["class_defs_size"],
        "method_total": method_total,
        "broken_class_data": broken,
        #: False 表示有类读不出来 → `method_total` 只是下界，不能当真值用。
        "complete": broken == 0,
        "class_names": [item["java_class"] for item in classes[:40]],
    }


def find(data: bytes, query: str = "", *, limit: int = 30) -> dict[str, Any]:
    """按类名/方法名搜索 → `{ok, query, results, total, truncated, class_total}`。

    `total` 是**实际返回的条数**（= `len(results)`，最多 `limit` 条）；
    `truncated=True` 说明还有命中没返回——此时 `total` 只是下界，
    不能当「一共命中多少个」用（那是数量错）。显示「共 N 个」前先看 `truncated`。
    """
    dex = Dex(data)
    raw = dex.find(query, limit=limit + 1)      # 多取一条用来判断是否被截断
    truncated = len(raw) > limit
    results = raw[:limit]
    return {"ok": bool(results), "query": query, "results": results,
            "total": len(results), "truncated": truncated,
            "class_total": dex.header["class_defs_size"]}


def methods_of(data: bytes, class_query: str, *, limit: int = 60) -> dict[str, Any]:
    """列出某个类的方法与字段（含签名与 code_off）——改 dex/smali 前先看这个。

    匹配优先级：完全等于类名 > 简单名相同 > 前缀 > 包含。否则查 `MainActivity`
    会先命中 `MainActivity$1$1` 这种匿名内部类（实测踩过）。

    **数量口径**：`method_count` / `field_count` 是全量真值；`methods` / `fields`
    只给前 `limit` 条，被截断时该类的 `truncated=True`（返回值顶层也有 `truncated`
    并在 `note` 里说明）。要拿全部方法请调大 `limit`。
    """
    dex = Dex(data)
    needle = str(class_query or "").strip().lower()
    scored: list[tuple[int, dict[str, Any]]] = []
    for class_def in dex.class_defs():
        java_name = class_def["java_class"].lower()
        descriptor = class_def["dex_class"].lower()
        simple = java_name.rsplit(".", 1)[-1]
        if not needle:
            rank = 3
        elif needle in (java_name, descriptor) or needle == simple:
            rank = 0
        elif simple.startswith(needle) or java_name.endswith("/" + needle):
            rank = 1
        elif needle in java_name or needle in descriptor:
            rank = 2
        else:
            continue
        scored.append((rank, class_def))
    scored.sort(key=lambda pair: (pair[0], len(pair[1]["java_class"]), pair[1]["java_class"]))
    matched = [item for _rank, item in scored[:5]]
    results = [
        {
            "class": item["java_class"],
            "descriptor": item["dex_class"],
            "superclass": _descriptor_to_java(item["superclass"]),
            "method_count": item["method_count"],
            "field_count": item["field_count"],
            "methods": item["methods"][:limit],
            "fields": item["fields"][:limit],
            # 列表被 limit 截断时**必须说出来**：method_count/field_count 仍是全量，
            # 但 methods/fields 只是前 limit 条。静默截断会被读成「这个类就这么多」。
            "truncated": item["method_count"] > limit or item["field_count"] > limit,
            "class_data_error": item.get("class_data_error", ""),
        }
        for item in matched
    ]
    note = ""
    clipped = [item["class"] for item in results if item["truncated"]]
    broken = [item["class"] for item in results if item["class_data_error"]]
    if clipped:
        note = (f"{len(clipped)} 个类的方法/字段超过 limit={limit}，列表已截断"
                "（method_count/field_count 仍是全量）")
    if broken:
        tail = (f"{len(broken)} 个类的 class_data 解析失败，方法列表不完整："
                + "、".join(broken[:3]))
        note = f"{note}；{tail}" if note else tail
    if not results:
        note = "没找到该类；用 apk-dex 加 query 先搜类名（区分大小写不敏感，可只给片段）"
    return {"ok": bool(results), "query": class_query, "classes": results,
            "truncated": bool(clipped), "note": note}


# --------------------------------------------------------------------------- #
# xref：最小字节码遍历（只认引用，不还原语义）
# --------------------------------------------------------------------------- #
def _payload_units(units: tuple[int, ...], offset: int) -> int:
    """`nop` 伪指令（payload）占用的单元数；结构不完整时保守返回 1。

    `nop` 的高字节为 01/02/03 时不是 nop，而是：
    - 01 packed-switch-payload：ident + size + first_key(2) + targets(size×2)
    - 02 sparse-switch-payload：ident + size + keys(size×2) + targets(size×2)
    - 03 fill-array-data-payload：ident + width + size(u32) + 数据（按 width×size 字节向上取整到单元）
    长度都按「单元」计，所以 fill-array-data 的数据部分要 ceil(width*size/2)。
    """
    high = units[offset] >> 8
    remaining = len(units) - offset
    if high == 0x01 and remaining >= 2:
        return min(4 + 2 * units[offset + 1], remaining)
    if high == 0x02 and remaining >= 2:
        return min(2 + 4 * units[offset + 1], remaining)
    if high == 0x03 and remaining >= 4:
        width = units[offset + 1]
        count = units[offset + 2] | (units[offset + 3] << 16)
        return min(4 + (width * count + 1) // 2, remaining)
    return 1


def _walk_insns(units: tuple[int, ...]) -> Iterator[tuple[int, int, int]]:
    """按 `INSN_UNITS` 遍历指令流 → (单元下标, opcode, 单元数)。

    末尾不完整时把最后一条的单元数截到剩余长度，保证「单元数之和 == len(units)」，
    调用方可以拿它做结构自检（测试里就是这么断言的）。
    """
    offset = 0
    total = len(units)
    while offset < total:
        opcode = units[offset] & 0xFF
        size = _payload_units(units, offset) if opcode == 0x00 else INSN_UNITS[opcode]
        size = max(1, min(size, total - offset))
        yield offset, opcode, size
        offset += size


def _ref_operand(units: tuple[int, ...], offset: int,
                 opcode: int) -> tuple[str, int] | None:
    """取指令的常量池引用 → (引用类型, 索引)；不是引用指令或操作数越界时返回 None。"""
    spec = _REF_OPERANDS.get(opcode)
    if spec is None:
        return None
    kind, relative, width = spec
    start = offset + relative
    if start + width > len(units):
        return None
    if width == 1:
        return kind, units[start]
    return kind, units[start] | (units[start + 1] << 16)


def _iter_refs(units: tuple[int, ...]) -> Iterator[tuple[int, int, str, int]]:
    """遍历指令流，只吐出带常量池引用的指令 → (单元下标, opcode, 引用类型, 索引)。"""
    for offset, opcode, _size in _walk_insns(units):
        operand = _ref_operand(units, offset, opcode)
        if operand is not None:
            yield offset, opcode, operand[0], operand[1]


def _read_code_units(dex: Dex, code_off: int) -> tuple[int, ...]:
    """`code_item` → insns 单元元组。

    布局：4 个 u16（registers/ins/outs/tries）+ debug_info_off(u32) + insns_size(u32)，
    insns 从 `code_off + 16` 开始，共 insns_size 个 16 位小端单元。
    越界（文件截断、偏移损坏）抛 `DexError`，由调用方决定跳过还是报错。
    """
    if code_off < 0 or code_off + 16 > len(dex.data):
        raise DexError(f"code_item 偏移越界：0x{code_off:x}")
    insns_size = _u32(dex.data, code_off + 12)
    start = code_off + 16
    if insns_size and start + 2 * insns_size > len(dex.data):
        raise DexError("code_item 的 insns 越界（文件被截断？）")
    if not insns_size:
        return ()
    return struct.unpack_from(f"<{insns_size}H", dex.data, start)


def _units_of(dex: Dex, code_off: int) -> tuple[int, ...] | None:
    """`_read_code_units` 的不抛版本：结构坏掉返回 None（调用方计数跳过）。"""
    try:
        return _read_code_units(dex, code_off)
    except (DexError, struct.error, IndexError):
        return None


def _mnemonic(opcode: int) -> str:
    """opcode → 常见助记符；未使用/不认识的 opcode 返回 `0xNN`。"""
    name = _MNEMONICS.get(opcode)
    return name if name else f"0x{opcode:02x}"


def _method_ref_text(dex: Dex, method_index: int) -> str:
    """method_idx → `L类;->方法(签名)`（smali 风格，便于直接 grep）。"""
    if not 0 <= method_index < dex.header["method_ids_size"]:
        return f"method#{method_index}"
    info = dex.method_info(method_index)
    return f"{info['class']}->{info['name']}{info['proto']}"


def _format_target(dex: Dex, kind: str, index: int) -> str:
    """把引用索引渲染成可读目标；解析失败返回空串（不抛）。"""
    try:
        if kind == "string":
            return dex.string(index)
        if kind == "method":
            return _method_ref_text(dex, index)
        if kind == "field":
            if not 0 <= index < dex.header["field_ids_size"]:
                return f"field#{index}"
            info = dex.field_info(index)
            return f"{info['class']}->{info['name']}:{info['type']}"
        if kind == "type":
            if not 0 <= index < dex.header["type_ids_size"]:
                return f"type#{index}"
            return dex.type_java(index)
        if kind == "proto":
            if not 0 <= index < dex.header["proto_ids_size"]:
                return f"proto#{index}"
            return dex.proto_signature(index)
        if kind == "call_site":
            return f"call_site#{index}"
        if kind == "method_handle":
            return f"method_handle#{index}"
    except (struct.error, IndexError, DexError):
        return ""
    return ""


def _open_dex(source: Any) -> "Dex | dict[str, Any]":
    """bytes → Dex；坏输入返回 `{"ok": False, "error": ...}`，绝不抛。

    只收 bytes/bytearray/memoryview：路径请调用方先用 zip/文件读取拿到字节，
    这样本模块保持「零 I/O 副作用」。
    """
    if isinstance(source, memoryview):
        source = source.tobytes()
    elif isinstance(source, bytearray):
        source = bytes(source)
    if not isinstance(source, bytes):
        return {"ok": False,
                "error": f"source 需要 DEX 字节（bytes/bytearray），收到 {type(source).__name__}；"
                         "先用 file/zip 读出 classes.dex 的字节再传进来"}
    if not source:
        return {"ok": False, "error": "source 是空字节，不是 DEX"}
    try:
        dex = Dex(source)
    except DexError as exc:
        return {"ok": False, "error": str(exc)}
    except (struct.error, IndexError, ValueError) as exc:
        return {"ok": False, "error": f"DEX 结构损坏，解析失败：{exc}"}
    # 截断校验在 `Dex.__init__` 里做（file_size + 6 张表的边界），这里不再重复。
    return dex


def _coerce_limit(limit: Any, *, default: int = 50, maximum: int = 5000) -> int:
    """limit 容错：非数字/None 用默认值，至少 1，最多 maximum。"""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, maximum))


def _norm_class_name(text: str) -> str:
    """类名归一化（只用于匹配）：去 `L...;` 包装、`.`→`/`、去空格、转小写。"""
    value = str(text or "").strip().replace(" ", "")
    if len(value) > 1 and value.startswith("L") and value.endswith(";"):
        value = value[1:-1]
    return value.replace(".", "/").casefold()


def _parse_method_query(query: str) -> tuple[str, str, str]:
    """拆 `类名->方法名(签名)` → (类名部分, 方法名, 签名片段)；缺的部分给空串。"""
    text = str(query or "").strip()
    class_part = ""
    if "->" in text:
        class_part, _, text = text.partition("->")
    name = text.strip()
    signature = ""
    paren = name.find("(")
    if paren >= 0:
        signature = name[paren:].strip()
        name = name[:paren].strip()
    return class_part.strip(), name, signature


def _method_matches(info: dict[str, Any], name: str, signature: str,
                    class_norm: str) -> bool:
    """方法名精确匹配（大小写不敏感）+ 可选类名包含 + 可选签名片段包含。"""
    if name and str(info.get("name") or "").casefold() != name.casefold():
        return False
    if class_norm and class_norm not in _norm_class_name(str(info.get("class") or "")):
        return False
    if signature:
        needle = signature.replace(" ", "")
        raw = str(info.get("proto") or "").replace(" ", "")
        readable = str(info.get("signature") or "").replace(" ", "")
        if needle not in raw and needle not in readable:
            return False
    return True


def _pick_class(dex: Dex, query: str) -> dict[str, Any] | None:
    """按「完全等于 > 简单名 > 前缀 > 包含」挑一个类（与 `methods_of` 的排序口径一致）。"""
    needle = str(query or "").strip().casefold()
    best: tuple[tuple[int, int, str], dict[str, Any]] | None = None
    for class_def in dex.class_defs():
        java_name = class_def["java_class"].casefold()
        descriptor = class_def["dex_class"].casefold()
        simple = java_name.rsplit(".", 1)[-1]
        if needle in (java_name, descriptor) or needle == simple:
            rank = 0
        elif simple.startswith(needle) or java_name.endswith("/" + needle):
            rank = 1
        elif needle in java_name or needle in descriptor:
            rank = 2
        else:
            continue
        key = (rank, len(java_name), java_name)
        if best is None or key < best[0]:
            best = (key, class_def)
    return best[1] if best else None


def _scan_note(note: str, skipped: int) -> str:
    """把「跳过了几个坏 code_item」拼到 note 末尾。"""
    if not skipped:
        return note
    tail = f"{skipped} 个 code_item 结构异常已跳过"
    return f"{note}；{tail}" if note else tail


# --------------------------------------------------------------------------- #
# xref：公开查询
# --------------------------------------------------------------------------- #
def find_string_refs(source: bytes, needle: str, *, limit: int = 50) -> dict[str, Any]:
    """哪些方法引用了**包含 needle** 的字符串（`const-string` / `const-string/jumbo`）。

    返回 `{"ok": True, "needle", "refs", "truncated", "scanned_methods", "skipped", "note"}`，
    `refs` 每条含 `class`（Java 名）/ `method` / `signature` / `code_off` /
    `insn_offset`（insns 内 16 位单元下标）/ `string`（字符串原文）。
    匹配是**大小写不敏感的子串**（域名、提示语都能只给片段）。

    `needle` 为空或没有命中时 `ok=True`、`refs=[]`，原因写在 `note`；坏输入才 `ok=False`。
    边界：只认常量字符串；出现在静态值、注解、debug_info 里的字符串不算「方法引用」。
    """
    loaded = _open_dex(source)
    if isinstance(loaded, dict):
        return loaded
    dex = loaded
    text = str(needle or "")
    if not text:
        return {"ok": True, "needle": "", "refs": [],
                "note": "needle 为空：给一个片段（域名、提示语、类名等）再查"}

    cap = _coerce_limit(limit)
    folded = text.casefold()
    refs: list[dict[str, Any]] = []
    scanned = 0
    skipped = 0
    truncated = False

    for class_def in dex.class_defs():
        for method in class_def["methods"]:
            code_off = method.get("code_off") or 0
            if not code_off:
                continue
            units = _units_of(dex, code_off)
            if units is None:
                skipped += 1
                continue
            scanned += 1
            for offset, _opcode, kind, index in _iter_refs(units):
                if kind != "string":
                    continue
                value = dex.string(index)
                if folded not in value.casefold():
                    continue
                refs.append({
                    "class": class_def["java_class"],
                    "method": method["name"],
                    "signature": method["signature"],
                    "code_off": code_off,
                    "insn_offset": offset,
                    "string": value,
                })
                if len(refs) >= cap:
                    truncated = True
                    break
            if truncated:
                break
        if truncated:
            break

    note = ""
    if not refs:
        note = f"没有方法引用包含 {text!r} 的字符串（可试更短片段；匹配不区分大小写）"
    elif truncated:
        note = f"已到 limit={cap}，可能还有更多引用；调大 limit 再看"
    return {"ok": True, "needle": text, "refs": refs, "truncated": truncated,
            "scanned_methods": scanned, "skipped": skipped,
            "note": _scan_note(note, skipped)}


def find_callers(source: bytes, method: str, *, limit: int = 50) -> dict[str, Any]:
    """谁调用了 `method`（`invoke-virtual/super/direct/static/interface` 及其 range 变体）。

    `method` 支持三种写法：

    - 简单名 `beta`；
    - `类名->方法名`（`Lcom/x/A;->beta` 或 `com.x.A->beta`），类名可只给片段；
    - 带签名片段 `beta(I)V` / `beta(Ljava/lang/String;)V`，用来区分重载。

    返回 `{"ok": True, "method", "callers", "truncated", "scanned_methods", "skipped", "note"}`，
    每条 `callers` 含 `caller_class` / `caller_method` / `signature`（调用方签名）/
    `insn_offset` / `callee`（被调方法 `L类;->方法(签名)`）/ `mnemonic`。
    没命中时 `ok=True`、`callers=[]` + `note`（不是错误）；坏输入才 `ok=False`。

    边界：按 `method_id` 里**声明的类**匹配，不做类型推导——`invoke-virtual` 打在接口上时，
    查实现类不会命中；要查某类自己的方法，用 `类名->方法名`。
    """
    loaded = _open_dex(source)
    if isinstance(loaded, dict):
        return loaded
    dex = loaded
    query = str(method or "").strip()
    class_part, name, signature = _parse_method_query(query)
    if not (name or signature or class_part):
        return {"ok": True, "method": "", "callers": [],
                "note": "method 为空：给方法名，或 类名->方法名、方法名加签名片段"}

    class_norm = _norm_class_name(class_part)
    cap = _coerce_limit(limit)
    method_total = dex.header["method_ids_size"]
    callers: list[dict[str, Any]] = []
    scanned = 0
    skipped = 0
    truncated = False

    for class_def in dex.class_defs():
        for caller in class_def["methods"]:
            code_off = caller.get("code_off") or 0
            if not code_off:
                continue
            units = _units_of(dex, code_off)
            if units is None:
                skipped += 1
                continue
            scanned += 1
            for offset, opcode, kind, index in _iter_refs(units):
                if kind != "method" or index >= method_total:
                    continue
                try:
                    info = dex.method_info(index)
                except struct.error:
                    continue
                if not _method_matches(info, name, signature, class_norm):
                    continue
                callers.append({
                    "caller_class": class_def["java_class"],
                    "caller_method": caller["name"],
                    "signature": caller["signature"],
                    "insn_offset": offset,
                    "callee": f"{info['class']}->{info['name']}{info['proto']}",
                    "mnemonic": _mnemonic(opcode),
                })
                if len(callers) >= cap:
                    truncated = True
                    break
            if truncated:
                break
        if truncated:
            break

    note = ""
    if not callers:
        note = (f"没有方法调用 {query!r}（可用简单名或 类名->方法名；"
                "签名片段可区分重载，如 foo(I)V）")
    elif truncated:
        note = f"已到 limit={cap}，可能还有更多调用方"
    return {"ok": True, "method": query, "callers": callers, "truncated": truncated,
            "scanned_methods": scanned, "skipped": skipped,
            "note": _scan_note(note, skipped)}


def method_insns(source: bytes, class_query: str, method: str) -> dict[str, Any]:
    """列出某方法字节码的**指令摘要**（不反汇编语义，只给引用目标）。

    `class_query` 是类名或片段（`class` 是 Python 关键字，所以参数名这样取）；
    `method` 支持简单名或带签名片段（`foo(I)V`）来区分重载；也接受 `类名->方法名`，
    此时类名必须与 `class_query` 一致，否则报不一致而不是硬套。

    返回 `{"ok": True, "class", "descriptor", "method", "signature", "code_off",
    "insns_size", "insns", "covered", "truncated", "note"}`，`insns` 每条：
    `insn_offset`（单元下标）/ `opcode`（整数）/ `mnemonic` / `target` / `units`。

    `target`：const-string 给字符串原文；invoke-* 给 `L类;->方法(签名)`；
    iget/iput/sget/sput 给 `L类;->字段:类型`；new-instance/check-cast 等给 Java 类名；
    其余（含未知 opcode）为空。未使用/不认识的 opcode 的 mnemonic 是 `0xNN`。

    找不到类/方法 → `ok=False` + `note`；坏输入 → `ok=False` + `error`。
    输出上限 `MAX_INSNS_OUT` 条，超出时 `truncated=True`，`covered` 是已覆盖单元数。
    """
    loaded = _open_dex(source)
    if isinstance(loaded, dict):
        return loaded
    dex = loaded
    class_query = str(class_query or "").strip()
    if not class_query:
        return {"ok": False, "error": "class 为空：需要类名或类名片段（如 MainActivity）"}
    class_def = _pick_class(dex, class_query)
    if class_def is None:
        return {"ok": False, "class": class_query,
                "note": f"没找到类 {class_query!r}；先用 find/methods_of 搜类名"}

    method_query = str(method or "").strip()
    class_part, name, signature = _parse_method_query(method_query)
    if class_part and _norm_class_name(class_part) not in _norm_class_name(class_def["java_class"]):
        return {"ok": False, "class": class_def["java_class"], "method": method_query,
                "note": f"method 参数里的类名 {class_part!r} 与 class 参数 {class_query!r} 不一致"}
    if not (name or signature):
        return {"ok": False, "class": class_def["java_class"],
                "note": "method 为空：需要方法名（可带签名片段）"}

    candidates = [item for item in class_def["methods"]
                  if _method_matches(item, name, signature, "")]
    if not candidates:
        return {"ok": False, "class": class_def["java_class"], "method": method_query,
                "note": f"类里没有匹配 {method_query!r} 的方法（方法名需完整；"
                        "签名片段可区分重载）"}
    with_code = [item for item in candidates if item.get("code_off")]
    if not with_code:
        return {"ok": False, "class": class_def["java_class"], "method": method_query,
                "signatures": [item["signature"] for item in candidates[:10]],
                "note": "匹配到的方法没有字节码（abstract/native 或 code_off=0）"}

    chosen = with_code[0]
    units = _units_of(dex, chosen["code_off"])
    if units is None:
        return {"ok": False, "class": class_def["java_class"], "method": chosen["name"],
                "code_off": chosen["code_off"],
                "error": "code_item 结构异常（insns 越界或头不完整）"}

    insns: list[dict[str, Any]] = []
    covered = 0
    truncated = False
    for offset, opcode, size in _walk_insns(units):
        if len(insns) >= MAX_INSNS_OUT:
            truncated = True
            break
        mnemonic = _mnemonic(opcode)
        if opcode == 0x00 and units[offset] >> 8 in _PAYLOAD_NAMES:
            mnemonic = _PAYLOAD_NAMES[units[offset] >> 8]
        operand = _ref_operand(units, offset, opcode)
        insns.append({
            "insn_offset": offset,
            "opcode": opcode,
            "mnemonic": mnemonic,
            "target": _format_target(dex, operand[0], operand[1]) if operand else "",
            "units": size,
        })
        covered += size

    note = ""
    if len(with_code) > 1:
        note = (f"匹配到 {len(with_code)} 个同名重载，返回第一个；"
                "用签名片段（如 foo(I)V）精确指定")
    if truncated:
        tail = f"输出上限 {MAX_INSNS_OUT} 条，只覆盖前 {covered} 个单元（共 {len(units)}）"
        note = f"{note}；{tail}" if note else tail
    return {"ok": True, "class": class_def["java_class"], "descriptor": class_def["dex_class"],
            "method": chosen["name"], "signature": chosen["signature"],
            "code_off": chosen["code_off"], "insns_size": len(units),
            "insns": insns, "covered": covered, "truncated": truncated, "note": note}


def describe() -> dict[str, Any]:
    return {
        "read": ["summarize", "find", "methods_of", "find_string_refs", "find_callers",
                 "method_insns", "Dex.class_defs"],
        "versions": [magic[4:7].decode() for magic in DEX_MAGICS],
        "limits": [
            "不做语义反汇编：只给结构、code_off 与指令摘要（不还原控制流/不求值）",
            "xref 按指令单元数表跳指令：0xe3~0xf9（ODEX 区）按 1 单元保守处理",
            "compact dex(cdex)/odex/vdex 结构不同，明确不支持",
            "MUTF-8 孤立代理对会替换成 U+FFFD",
            "单 dex 上限 64MB；不做校验和验证（只报 adler32/sha1 供比对）",
        ],
    }
