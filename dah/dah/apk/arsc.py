"""dah/apk/arsc.py —— `resources.arsc`（Android 资源表）解析与字符串改写。

## 为什么需要它

APK 里改了 `AndroidManifest.xml` 的 `android:label` 只会显示成 `@0x7f040000`——
真正显示的文字在 `resources.arsc` 里。想改应用名、界面文案、界面提示，
**必须改这张表**。`dah/apk/zip.py` 能替换任何条目，但没有 ARSC 解析就没法「改字符串值」：
你不知道该改哪个条目，也不知道改完是否还在合法结构里。

## 二进制布局（AOSP `ResourceTypes.h`，本文件按它实现）

    ResTable_header (type=0x0002, headerSize=12, size, packageCount)
      ResStringPool (type=0x0001)        ← 全局字符串池：TYPE_STRING 的值是这里的下标
      ResTable_package[] (type=0x0200)
        name[128]（UTF-16 包名）· id · typeStrings/keyStrings（**相对 package 起点**的偏移）
        ↳ typeStrings 子池（"string"/"drawable"/…）
        ↳ keyStrings 子池（"app_name"/"ic_launcher"/…）
        ↳ ResTable_typeSpec (0x0202) / ResTable_type (0x0201)：条目偏移数组 + ResTable_entry
             ResTable_entry{size, flags, key} 之后跟 Res_value{size, res0, dataType, data}

**关键不对称（决定了改写策略）**：`Res_value` 里的字符串是**全局池下标**，不是偏移。
所以改一个字符串只需重建全局池、保持其它字符串下标不变；package 内部的偏移都是
相对各自 chunk 起点的，全局池长度变化不影响它们。本模块就是利用这一点做「等位替换」。

## 能力

读：`parse` / `find` / `summarize` / `resolve_string_index`。

写（三个入口，返回统一的 ``{ok, changed, dry_run, note, ...}``）：

- `patch_value(path_or_bytes, key, value, out=None, dry_run=False)` —— 改**既有条目**的值，
  支持 string / color / integer / bool / dimension 五类。类型不兼容（如 reference 条目写 dimension）
  会**拒绝并说明原因**，不写坏半个字节；
- `add_string(path_or_bytes, value, name=None, out=None, dry_run=False)` —— 在 `string` 类型的
  默认 config 块里**追加**一条条目（重建全局池 + keyStrings + typeSpec + type 块偏移表）；
- `remove_string(path_or_bytes, key, out=None, dry_run=False)` —— 把条目的 `Res_value` **置空**
  （`TYPE_NULL`），保留占位（不是压缩）。

## 诚实边界

- `patch_value` 只改既有条目的 `Res_value`；reference（`@0x…`）、`bag`/`style`（complex）、
  float/fraction 等类型拒绝写入并给原因；
- `add_string` 只在**已有的 `string` 类型默认 config 块**上追加：不新建类型（typeStrings）、
  不新建 config 变体（夜间/语言/屏幕密度各是独立 type 块，本工具不生成）；
- `remove_string` 是**置空**不是压缩：条目占位与条目总数不变，旧字符串留在池里成为孤儿（不影响解析）；
- 相同字符串在池里会被去重共享，改一个下标会影响所有引用者——`patch_value` 会**如实报出**受影响的条目；
- 带 style 的字符串池不重建（会破坏样式索引）；sparse entry（`FLAG_SPARSE`）与 `FLAG_OFFSET16`
  （Android 14+ 的 16 位偏移）不写入；
- 不解析 `style`/`bag` 的 map 内容，只报 `complex=true` 与 map 数量；不改 lib/overlayable 等高级 chunk；
  不重算签名与 resources.arsc 之外的任何文件。
"""

from __future__ import annotations

import math
import re
import struct
from pathlib import Path, PurePosixPath
from typing import Any

# ---------------------------------------------------------------------------
# 常量（AOSP ResourceTypes.h）
# ---------------------------------------------------------------------------
RES_STRING_POOL_TYPE = 0x0001
RES_TABLE_TYPE = 0x0002
RES_TABLE_PACKAGE_TYPE = 0x0200
RES_TABLE_TYPE_TYPE = 0x0201
RES_TABLE_TYPE_SPEC_TYPE = 0x0202

SPANISH_FLAG_SORTED = 1 << 0
SPANISH_FLAG_UTF8 = 1 << 8

ENTRY_FLAG_COMPLEX = 0x0001
ENTRY_FLAG_PUBLIC = 0x0002
ENTRY_FLAG_WEAK = 0x0004

NO_ENTRY = 0xFFFFFFFF
TYPE_FLAG_SPARSE = 0x01
TYPE_FLAG_OFFSET16 = 0x02

#: Res_value.dataType → 语义（只列有意义的）
VALUE_TYPES: dict[int, str] = {
    0x00: "null", 0x01: "reference", 0x02: "attribute", 0x03: "string",
    0x04: "float", 0x05: "dimension", 0x06: "fraction",
    0x07: "dynamic_reference", 0x08: "dynamic_attribute",
    0x10: "int_dec", 0x11: "int_hex", 0x12: "int_boolean",
    0x1C: "color_argb8", 0x1D: "color_rgb8", 0x1E: "color_argb4", 0x1F: "color_rgb4",
}

#: 尺寸/分数单位（dimension 高 4 位）
DIMENSION_UNITS = ("px", "dip", "sp", "pt", "in", "mm")
FRACTION_UNITS = ("%", "%p")

#: `ResTable_config` 各字段的枚举值 → 限定符文本（AOSP ResourceTypes.h）
CONFIG_ORIENTATION = {1: "port", 2: "land", 3: "square"}
CONFIG_TOUCHSCREEN = {1: "notouch", 2: "stylus", 3: "finger"}
CONFIG_KEYBOARD = {1: "nokeys", 2: "qwerty", 3: "12key"}
CONFIG_NAVIGATION = {1: "nonav", 2: "dpad", 3: "trackball", 4: "wheel"}
CONFIG_KEYS_HIDDEN = {1: "keysexposed", 2: "keyshidden", 3: "keyssoft"}
CONFIG_NAV_HIDDEN = {1: "navexposed", 2: "navhidden"}
CONFIG_SCREEN_SIZE = {1: "small", 2: "normal", 3: "large", 4: "xlarge"}
CONFIG_SCREEN_LONG = {0x10: "notlong", 0x20: "long"}
CONFIG_UI_MODE_TYPE = {1: "normal", 2: "desk", 3: "car", 4: "television",
                       5: "appliance", 6: "watch", 7: "vrheadset"}
CONFIG_UI_MODE_NIGHT = {0x10: "notnight", 0x20: "night"}
CONFIG_SCREEN_ROUND = {1: "notround", 2: "round"}
CONFIG_WIDE_COLOR_GAMUT = {1: "nowidecg", 2: "widecg"}
CONFIG_HDR = {0x04: "lowdr", 0x08: "highdr"}
#: 密度：0xFFFE/0xFFFF 是 AOSP 的哨兵值，直接拼 "{n}dpi" 会得到 "65534dpi" 这种假值
CONFIG_DENSITY_NAMES = {0: "", 120: "ldpi", 160: "mdpi", 213: "tvdpi", 240: "hdpi",
                        320: "xhdpi", 480: "xxhdpi", 640: "xxxhdpi",
                        0xFFFE: "anydpi", 0xFFFF: "nodpi"}


def _unpack_language_or_region(chars: bytes, base: int) -> str:
    """AOSP `unpackLanguageOrRegion`：3 字母语言/地区被压成 15 位（base 31）。

    AOSP 的 `packLanguageOrRegion` 把**第一个**字符放在 `in[1]` 的低 5 位，
    第三个字符放在 `in[0]` 的高位；解包顺序写反会把地区 `419` 解成 `914`。
    """
    if len(chars) < 2 or chars[0] == 0:
        return ""
    if chars[0] & 0x80:
        first, second = chars[0], chars[1]
        third = (first & 0x7C) >> 2
        middle = ((first & 0x03) << 3) | ((second & 0xE0) >> 5)
        head = second & 0x1F
        return "".join(chr(base + value) for value in (head, middle, third))
    return chars[:2].decode("ascii", "replace").strip("\x00")


class ArscError(ValueError):
    """资源表结构不合法/不支持的形态。"""


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _chunk(data: bytes, offset: int) -> tuple[int, int, int]:
    """读 ResChunk_header → (type, headerSize, size)。"""
    if offset + 8 > len(data):
        raise ArscError(f"chunk 头越界（offset={offset}）")
    kind, header, size = struct.unpack_from("<HHI", data, offset)
    if size < 8 or offset + size > len(data):
        raise ArscError(f"chunk size 不合法：type=0x{kind:04x} size={size}")
    return kind, header, size


def _pad4(value: int) -> int:
    return (value + 3) & ~3


# ---------------------------------------------------------------------------
# 字符串池
# ---------------------------------------------------------------------------
def read_pool(data: bytes, offset: int) -> dict[str, Any]:
    """解析一个 ResStringPool，返回 ``{strings, utf8, chunk:{offset,header,size}, start}``。

    字符串长度前缀是**变长**的：UTF-8 池用 1 或 2 字节（`(len & 0x80)` 决定），
    UTF-16 池用 2 字节（`(len & 0x8000)` 决定）。这段很容易写错，
    写错的症状是「前几个字符串正常、后面全乱码」。
    """
    kind, header, size = _chunk(data, offset)
    if kind != RES_STRING_POOL_TYPE:
        raise ArscError(f"不是字符串池：type=0x{kind:04x} @{offset}")
    count, style_count, flags = struct.unpack_from("<III", data, offset + 8)
    strings_start = _u32(data, offset + 20)
    styles_start = _u32(data, offset + 24)
    utf8 = bool(flags & SPANISH_FLAG_UTF8)
    offsets_base = offset + header
    strings: list[str] = []
    for index in range(count):
        entry = _u32(data, offsets_base + 4 * index)
        cursor = offset + strings_start + entry
        if utf8:
            # UTF-16 长度（1~2 字节）再跟 UTF-8 长度（1~2 字节）
            first = data[cursor]
            cursor += 1
            if first & 0x80:
                cursor += 1
            second = data[cursor]
            cursor += 1
            byte_len = second
            if second & 0x80:
                byte_len = ((second & 0x7F) << 8) | data[cursor]
                cursor += 1
            raw = data[cursor:cursor + byte_len]
            strings.append(raw.decode("utf-8", "replace"))
        else:
            length = _u16(data, cursor)
            cursor += 2
            if length & 0x8000:
                length = ((length & 0x7FFF) << 16) | _u16(data, cursor)
                cursor += 2
            raw = data[cursor:cursor + length * 2]
            strings.append(raw.decode("utf-16-le", "replace"))
    return {"strings": strings, "utf8": utf8,
            "chunk": {"offset": offset, "header": header, "size": size},
            "style_count": style_count, "styles_start": styles_start,
            "strings_start": strings_start}


def build_pool(strings: list[str], *, utf8: bool = True) -> bytes:
    """按原池的风格重建字符串池（保持下标顺序）。

    只做「等位重建」：字符串数量与顺序必须与原池一致，否则所有引用都会错位。
    """
    encoded: list[bytes] = []
    for text in strings:
        if utf8:
            payload = text.encode("utf-8")
            utf16_len = len(text.encode("utf-16-le")) // 2
            head = bytearray()
            if utf16_len > 0x7F:
                head += bytes([0x80 | ((utf16_len >> 8) & 0x7F), utf16_len & 0xFF])
            else:
                head += bytes([utf16_len])
            if len(payload) > 0x7F:
                head += bytes([0x80 | ((len(payload) >> 8) & 0x7F), len(payload) & 0xFF])
            else:
                head += bytes([len(payload)])
            encoded.append(bytes(head) + payload + b"\x00")
        else:
            payload = text.encode("utf-16-le")
            units = len(payload) // 2
            head = bytearray()
            if units > 0x7FFF:
                head += struct.pack("<H", 0x8000 | (units >> 16))
                head += struct.pack("<H", units & 0xFFFF)
            else:
                head += struct.pack("<H", units)
            encoded.append(bytes(head) + payload + b"\x00\x00")

    count = len(encoded)
    offsets: list[int] = []
    cursor = 0
    for item in encoded:
        offsets.append(cursor)
        cursor += _pad4(len(item))
    header_size = 28
    strings_start = header_size + 4 * count
    body = bytearray()
    for item in encoded:
        body += item
        body += b"\x00" * (_pad4(len(item)) - len(item))
    total = strings_start + len(body)
    out = bytearray()
    out += struct.pack("<HHI", RES_STRING_POOL_TYPE, header_size, total)
    out += struct.pack("<III", count, 0, SPANISH_FLAG_UTF8 if utf8 else 0)
    out += struct.pack("<II", strings_start, 0)
    for value in offsets:
        out += struct.pack("<I", value)
    out += body
    return bytes(out)


def replace_string(data: bytes, index: int, new_value: str) -> tuple[bytes, str]:
    """把全局池第 ``index`` 个字符串换掉，返回 ``(新 arsc 字节, 影响说明)``。

    做法：重建全局池（下标不变）→ 拼回 `ResTable_header.size` → 其余 chunk 原样接在后面。
    package 内部的偏移都是相对各自 chunk 起点，所以全局池变长/变短不影响它们。
    """
    kind, header, size = _chunk(data, 0)
    if kind != RES_TABLE_TYPE:
        raise ArscError(f"不是 resources.arsc：type=0x{kind:04x}")
    pool_offset = header
    pool = read_pool(data, pool_offset)
    strings = list(pool["strings"])
    if index < 0 or index >= len(strings):
        raise ArscError(f"字符串下标越界：{index}（池大小 {len(strings)}）")
    if pool["style_count"]:
        raise ArscError("该池带 style，重建会破坏样式索引，本工具不处理（请用 apktool）")
    old_value = strings[index]
    strings[index] = new_value
    new_pool = build_pool(strings, utf8=bool(pool["utf8"]))
    tail = data[pool_offset + pool["chunk"]["size"]:]
    total = header + len(new_pool) + len(tail)
    out = bytearray()
    out += struct.pack("<HHI", RES_TABLE_TYPE, header, total)
    out += data[8:header]  # packageCount 等
    out += new_pool
    out += tail
    return bytes(out), f"字符串 #{index}: {old_value!r} → {new_value!r}"


# ---------------------------------------------------------------------------
# 值解码
# ---------------------------------------------------------------------------
def _complex_to_float(value: int) -> float:
    """complex 值（dimension/fraction 的 data）→ 浮点数。

    AOSP `ResourceTypes.h` 的布局：unit 占 bit0-3、radix 占 bit4-5、
    mantissa 占 bit8-31（`COMPLEX_MANTISSA_SHIFT = 8`，即实际尾数已左移 8 位存放）。
    radix 是「定点小数点位置」，`complexToFloat` = 尾数 * RADIX_MULTS[radix]：

    | radix | 名字    | 定点        | 本实现用的除数（尾数已含 <<8） |
    |-------|---------|-------------|------------------------------|
    | 0     | `23p0`  | `0xnnnnnn.0`| 2^8                          |
    | 1     | `16p7`  | `0xnnnn.nn` | 2^15                         |
    | 2     | `8p15`  | `0xnn.nnnn` | 2^23                         |
    | 3     | `0p23`  | `0x0.nnnnnn`| 2^31                         |

    尾数是 24 位**补码**：bit31 置位表示负数（实测 aapt2 写 `-3dp` 得到 data=0xfffffd01）。
    历史坑：旧实现把除数表写成 ``(23, 16, 8, 0)``，于是 12dp 被算成 0.000366dp。
    """
    mantissa = value & 0xFFFFFF00          # 24 位 mantissa（左移 8 位存放）
    radix = (value >> 4) & 0x3
    if value & 0x80000000:                 # bit31 是 24 位尾数的符号位
        mantissa = -(2 ** 32 - mantissa)
    multiplier = (1 << 8, 1 << 15, 1 << 23, 1 << 31)[radix]
    return mantissa / multiplier


def decode_value(data_type: int, data: int, pool: list[str]) -> tuple[str, Any]:
    """Res_value → ``(可读文本, 原始值)``。文本尽量贴近 Android 语义（`@0x7f040000` / `#FF0000`）。"""
    kind = VALUE_TYPES.get(data_type, f"unknown(0x{data_type:02x})")
    if data_type == 0x00:
        return "null", None
    if data_type in (0x01, 0x02, 0x07, 0x08):
        return f"@0x{data:08x}", data
    if data_type == 0x03:
        text = pool[data] if 0 <= data < len(pool) else f"<池下标越界 {data}>"
        return text, data
    if data_type == 0x04:
        # TYPE_FLOAT 的 data 是 IEEE-754 单精度**位模式**，不是 dimension 的 complex 定点编码。
        # 按 complex 解会得到「0.3 → 32051.2」这种假值（dimension 的 radix 表用错了地方）。
        number = struct.unpack("<f", struct.pack("<I", data & 0xFFFFFFFF))[0]
        return f"{number:g}f", number
    if data_type == 0x05:
        unit = DIMENSION_UNITS[(data >> 0) & 0xF] if (data & 0xF) < len(DIMENSION_UNITS) else "?"
        return f"{_complex_to_float(data & ~0xF):g}{unit}", data
    if data_type == 0x06:
        unit = FRACTION_UNITS[(data & 0xF)] if (data & 0xF) < len(FRACTION_UNITS) else "?"
        return f"{_complex_to_float(data & ~0xF) * 100:g}{unit}", data
    if data_type == 0x12:
        return ("true" if data else "false"), bool(data)
    if data_type == 0x11:
        return f"0x{data:x}", data
    if data_type in (0x1C, 0x1D, 0x1E, 0x1F):
        return f"#{data:08X}", data
    if data_type == 0x10:
        # 有符号 32 位
        signed = data - (1 << 32) if data & 0x80000000 else data
        return str(signed), signed
    return f"{kind}:0x{data:08x}", data


# ---------------------------------------------------------------------------
# 表解析
# ---------------------------------------------------------------------------
def parse(data: bytes, *, max_entries: int = 4000) -> dict[str, Any]:
    """解析整张资源表 → ``{packages, strings, entries, configs, truncated}``。

    ``entries`` 每条：``{package, type, key, name, res_id, value, raw, data_type,
    complex, config, configs:[...]}``；``name`` 是 ``type/key`` 形式便于人读。
    """
    kind, header, total = _chunk(data, 0)
    if kind != RES_TABLE_TYPE:
        raise ArscError(f"不是 resources.arsc：type=0x{kind:04x}（前 2 字节应为 02 00）")
    package_count = _u32(data, 8)
    offset = header
    global_pool: list[str] = []
    packages: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    truncated = False

    while offset + 8 <= min(total, len(data)):
        kind, chunk_header, chunk_size = _chunk(data, offset)
        if kind == RES_STRING_POOL_TYPE and not global_pool:
            pool = read_pool(data, offset)
            global_pool = pool["strings"]
        elif kind == RES_TABLE_PACKAGE_TYPE:
            package = _parse_package(data, offset, chunk_header, chunk_size,
                                     global_pool, entries, max_entries)
            packages.append(package)
            if len(entries) >= max_entries:
                truncated = True
                break
        offset += chunk_size

    return {
        "package_count": package_count,
        "packages": packages,
        "strings": global_pool,
        "entries": entries,
        "truncated": truncated,
        "size": len(data),
    }


def _parse_package(data: bytes, offset: int, header: int, size: int,
                   global_pool: list[str], entries: list[dict[str, Any]],
                   max_entries: int) -> dict[str, Any]:
    package_id = _u32(data, offset + 8)
    raw_name = data[offset + 12:offset + 12 + 256]
    name = raw_name.decode("utf-16-le", "replace").split("\x00")[0]
    type_strings, _last_public_type, key_strings, _last_public_key = struct.unpack_from(
        "<IIII", data, offset + 12 + 256)
    types: list[str] = []
    keys: list[str] = []
    try:
        types = read_pool(data, offset + type_strings)["strings"]
    except ArscError:
        pass
    try:
        keys = read_pool(data, offset + key_strings)["strings"]
    except ArscError:
        pass

    cursor = offset + header
    end = offset + size
    while cursor + 8 <= end:
        kind, chunk_header, chunk_size = _chunk(data, cursor)
        if kind == RES_TABLE_TYPE_TYPE:
            _parse_type(data, cursor, chunk_header, chunk_size, package_id, name,
                        types, keys, global_pool, entries, max_entries)
            if len(entries) >= max_entries:
                break
        cursor += chunk_size
    return {"id": package_id, "name": name, "types": types, "keys": keys,
            "type_count": len(types), "key_count": len(keys)}


def _parse_type(data: bytes, offset: int, header: int, size: int, package_id: int,
                package_name: str, types: list[str], keys: list[str],
                global_pool: list[str], entries: list[dict[str, Any]],
                max_entries: int) -> None:
    type_id = data[offset + 8]
    flags = data[offset + 9]
    entry_count = _u32(data, offset + 12)
    entries_start = _u32(data, offset + 16)
    type_name = types[type_id - 1] if 0 < type_id <= len(types) else f"type{type_id}"
    config = _read_config(data, offset + 20, header - 20)

    if flags & TYPE_FLAG_SPARSE:
        entries.append({
            "package": package_name, "type": type_name, "key": "<sparse>", "name": "",
            "res_id": "", "value": "<sparse entry 不支持>", "raw": None,
            "data_type": "unsupported", "complex": False, "config": config,
        })
        return
    if flags & TYPE_FLAG_OFFSET16:
        entry_count = min(entry_count, 0xFFFF)

    offsets_base = offset + header
    for index in range(min(entry_count, max_entries)):
        if offsets_base + 4 * index + 4 > len(data):
            break
        entry_offset = _u32(data, offsets_base + 4 * index)
        if entry_offset == NO_ENTRY:
            continue
        position = offset + entries_start + entry_offset
        if position + 8 > len(data):
            continue
        entry_size, entry_flags = struct.unpack_from("<HH", data, position)
        key_index = _u32(data, position + 4)
        key_name = keys[key_index] if 0 <= key_index < len(keys) else f"key{key_index}"
        record: dict[str, Any] = {
            "package": package_name,
            "type": type_name,
            "key": key_name,
            "name": f"{type_name}/{key_name}",
            "res_id": f"0x{package_id:02x}{type_id:02x}{index:04x}",
            "config": config,
            "complex": bool(entry_flags & ENTRY_FLAG_COMPLEX),
        }
        if entry_flags & ENTRY_FLAG_COMPLEX:
            parent = _u32(data, position + 8) if entry_size >= 16 else 0
            count = _u32(data, position + 12) if entry_size >= 16 else 0
            record.update({"value": f"<bag: parent=0x{parent:08x} items={count}>",
                           "raw": None, "data_type": "complex", "bag_items": count})
        else:
            value_offset = position + entry_size
            if value_offset + 8 > len(data):
                continue
            _vsize, _res0, data_type, raw = struct.unpack_from("<HBBI", data, value_offset)
            text, decoded = decode_value(data_type, raw, global_pool)
            record.update({"value": text, "raw": raw, "data_type": VALUE_TYPES.get(data_type, "?")})
        entries.append(record)


def _read_config(data: bytes, offset: int, available: int) -> str:
    """`ResTable_config` → 限定符文本（按 AOSP 限定符优先级用 `/` 连接），默认配置返回 ``default``。

    只读 ``min(config.size, available)`` 范围内的字节：不少表的 config 比 64 字节短，
    越界读会把后面 chunk 的字节当成限定符，解出**根本不存在的配置**。
    """
    if available < 4:
        return "default"
    try:
        declared = _u32(data, offset)
    except struct.error:
        return "default"
    if declared < 8:
        return "default"
    limit = min(declared, available)

    def u8(pos: int) -> int:
        return data[offset + pos] if pos + 1 <= limit else 0

    def u16(pos: int) -> int:
        return _u16(data, offset + pos) if pos + 2 <= limit else 0

    def raw(pos: int, length: int) -> bytes:
        return data[offset + pos:offset + pos + length] if pos + length <= limit else b""

    def pick(mapping: dict[int, str], value: int) -> str:
        return mapping.get(value, "")

    bits: list[str] = []
    mcc, mnc = u16(4), u16(6)
    if mcc:
        bits.append(f"mcc{mcc}")
    if mnc:
        bits.append(f"mnc{mnc}")

    language = _unpack_language_or_region(raw(8, 2), 0x61)
    region = _unpack_language_or_region(raw(10, 2), 0x30)
    if language and region:
        bits.append(f"{language}-{region}")
    elif language or region:
        bits.append(language or region)
    script = raw(36, 4).decode("ascii", "replace").strip("\x00")
    variant = raw(40, 8).decode("ascii", "replace").strip("\x00")
    if script:
        bits.append(script)
    if variant:
        bits.append(variant)

    # 布局方向在 screenLayout 的高 2 位（AOSP MASK_LAYOUTDIR=0xC0），不在 inputFlags：
    # 实测 `values-ldltr` 只把 config[28] 置 0x40、`values-ldrtl` 置 0x80，inputFlags 全 0。
    input_flags = u8(18)
    screen_layout = u8(28)
    direction = screen_layout & 0xC0
    if direction == 0x40:
        bits.append("ldltr")
    elif direction == 0x80:
        bits.append("ldrtl")

    smallest_dp = u16(30)
    if smallest_dp:
        bits.append(f"sw{smallest_dp}dp")
    width_dp = u16(32)
    if width_dp:
        bits.append(f"w{width_dp}dp")
    height_dp = u16(34)
    if height_dp:
        bits.append(f"h{height_dp}dp")

    bits.extend(filter(None, (
        pick(CONFIG_SCREEN_SIZE, screen_layout & 0x0F),
        pick(CONFIG_SCREEN_LONG, screen_layout & 0x30),
    )))

    for value in (pick(CONFIG_ORIENTATION, u8(12)),
                  pick(CONFIG_UI_MODE_TYPE, u8(29) & 0x0F),
                  pick(CONFIG_UI_MODE_NIGHT, u8(29) & 0x30),
                  # 实测：screenLayout2 在 48、colorMode 在 49（紧跟 localeVariant[8]@40）
                  pick(CONFIG_SCREEN_ROUND, u8(48) & 0x03),
                  pick(CONFIG_WIDE_COLOR_GAMUT, u8(49) & 0x03),
                  pick(CONFIG_HDR, u8(49) & 0x0C)):
        if value:
            bits.append(value)

    density = u16(14)
    if density:
        bits.append(CONFIG_DENSITY_NAMES.get(density) or f"{density}dpi")

    for value in (pick(CONFIG_TOUCHSCREEN, u8(13)),
                  pick(CONFIG_KEYBOARD, u8(16)),
                  pick(CONFIG_KEYS_HIDDEN, input_flags & 0x03),
                  pick(CONFIG_NAVIGATION, u8(17)),
                  # NAVHIDDEN 在 inputFlags 的 bit2-3（0x0C），要右移 2 位才对上 1/2
                  pick(CONFIG_NAV_HIDDEN, (input_flags & 0x0C) >> 2)):
        if value:
            bits.append(value)

    screen_w, screen_h = u16(20), u16(22)
    if screen_w or screen_h:
        bits.append(f"{screen_w}x{screen_h}")
    sdk, minor = u16(24), u16(26)
    if sdk:
        bits.append(f"v{sdk}" + (f".{minor}" if minor else ""))
    return "/".join(bits) if bits else "default"


# ---------------------------------------------------------------------------
# 高层查询
# ---------------------------------------------------------------------------
def summarize(data: bytes, *, max_entries: int = 4000) -> dict[str, Any]:
    """紧凑摘要（给 `ops`/help 用）：包名/类型/条目数/前若干条。"""
    table = parse(data, max_entries=max_entries)
    entries = table["entries"]
    by_type: dict[str, int] = {}
    for item in entries:
        by_type[item["type"]] = by_type.get(item["type"], 0) + 1
    return {
        "ok": True,
        "packages": [{"id": item["id"], "name": item["name"],
                      "types": item["type_count"], "keys": item["key_count"]}
                     for item in table["packages"]],
        "string_count": len(table["strings"]),
        "entry_count": len(entries),
        "by_type": dict(sorted(by_type.items(), key=lambda pair: -pair[1])),
        "truncated": table["truncated"],
        "strings": table["strings"][:40],
        "size": table["size"],
    }


def find(data: bytes, query: str = "", *, type_: str = "", limit: int = 40) -> dict[str, Any]:
    """按名字/值搜条目：``query`` 同时匹配 ``type/key`` 与解码后的值（不区分大小写）。"""
    table = parse(data, max_entries=20000)
    needle = str(query or "").strip().lower()
    results: list[dict[str, Any]] = []
    for item in table["entries"]:
        if type_ and item["type"] != type_:
            continue
        if needle and needle not in item["name"].lower() \
                and needle not in str(item["value"]).lower():
            continue
        results.append(item)
        if len(results) >= limit:
            break
    return {"ok": bool(results), "query": query, "type": type_,
            "results": results, "total": len(results),
            "entry_count": len(table["entries"])}


def resolve_string_index(data: bytes, entry_name: str) -> tuple[int, dict[str, Any]]:
    """``type/key`` → 全局池下标（只对 string 类型条目有意义）。"""
    table = parse(data, max_entries=20000)
    target = str(entry_name or "").strip()
    if "/" not in target:
        target = f"string/{target}"
    for item in table["entries"]:
        if item["name"].lower() != target.lower():
            continue
        if item["data_type"] != "string":
            raise ArscError(f"{item['name']} 不是字符串条目（dataType={item['data_type']}）："
                            f"只有字符串值能改写")
        return int(item["raw"]), item
    raise ArscError(f"没找到条目 {target}；用 sub=apk-arsc 加 query 先看有哪些")


def patch_string(data: bytes, entry_name: str, new_value: str) -> dict[str, Any]:
    """改一个字符串资源的值，返回 ``{ok, arsc, entry, index, old, new, shared}``。

    ``shared`` 列出**所有**引用同一池下标的条目——Android 会去重相同字符串，
    改一处可能同时影响多处，这一点必须让调用方看见。
    """
    index, entry = resolve_string_index(data, entry_name)
    table = parse(data, max_entries=20000)
    shared = [item["name"] for item in table["entries"]
              if item["data_type"] == "string" and item["raw"] == index]
    new_data, description = replace_string(data, index, new_value)
    return {
        "ok": True,
        "arsc": new_data,
        "entry": entry,
        "index": index,
        "old": str(entry["value"]),
        "new": new_value,
        "description": description,
        "shared": shared,
    }


# ---------------------------------------------------------------------------
# 写入：值编码（文本 → Res_value.data）
# ---------------------------------------------------------------------------
#: `patch_value` 支持的目标类型 → 写入时用的 Res_value.dataType
WRITE_KINDS: dict[str, int] = {
    "string": 0x03,
    "color": 0x1C,
    "integer": 0x10,
    "bool": 0x12,
    "dimension": 0x05,
}

#: 用户写的别名 → 规范名（`int` / `boolean` / `dimen` 都认）
KIND_ALIASES: dict[str, str] = {
    "string": "string", "str": "string", "text": "string",
    "color": "color", "colour": "color",
    "integer": "integer", "int": "integer",
    "bool": "bool", "boolean": "bool",
    "dimension": "dimension", "dimen": "dimension", "dim": "dimension",
}

#: 目标类型允许的「当前类型」：空条目（TYPE_NULL）可以写成任何类型
WRITABLE_FROM: dict[str, frozenset[int]] = {
    "string": frozenset({0x03, 0x00}),
    "color": frozenset({0x1C, 0x1D, 0x1E, 0x1F, 0x00}),
    "integer": frozenset({0x10, 0x11, 0x00}),
    "bool": frozenset({0x12, 0x00}),
    "dimension": frozenset({0x05, 0x00}),
}

#: 当前 dataType → 规范类型名（值推断与报错文案用）
_KIND_OF_DATA_TYPE: dict[int, str] = {
    0x03: "string",
    0x1C: "color", 0x1D: "color", 0x1E: "color", 0x1F: "color",
    0x10: "integer", 0x11: "integer",
    0x12: "bool", 0x05: "dimension", 0x00: "null",
}

#: dimension 单位名 → AOSP `COMPLEX_UNIT_*` 编号
DIMENSION_UNIT_CODES: dict[str, int] = {
    "px": 0, "dp": 1, "dip": 1, "sp": 2, "pt": 3, "in": 4, "mm": 5,
}

#: 这些资源类型名下的空条目默认按字符串写（`string/`、`drawable/` 等装的都是文本路径）
_STRINGISH_TYPE_NAMES = frozenset(
    {"string", "drawable", "mipmap", "xml", "raw", "anim", "layout", "menu", "array"}
)

_COLOR_PATTERN = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_INTEGER_PATTERN = re.compile(r"^[+-]?(?:\d+|0[xX][0-9a-fA-F]+)$")
_DIMENSION_PATTERN = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([a-zA-Z]+)$")
_BOOL_PATTERN = re.compile(r"^(?:true|false)$", re.IGNORECASE)


def _align_up(value: int, align: int) -> int:
    """向上取整到 ``align`` 的倍数（align 为 1/2/4/8 这样的 2 的幂）。"""
    if align <= 1:
        return value
    return (value + align - 1) & ~(align - 1)


def encode_color(text: str) -> int:
    """``#RRGGBB`` / ``#AARRGGBB`` → ARGB 整型（`TYPE_INT_COLOR_ARGB8` 的 data）。

    6 位写法按 Android 语义补成不透明（alpha=0xFF）；只认 6/8 位，#RGB 简写要用户自己展开——
    省事一半但 guessing 容易写出错误颜色。
    """
    raw = str(text).strip()
    if not _COLOR_PATTERN.match(raw):
        raise ArscError(f"color 写法不合法：{text!r}（只认 #RRGGBB 或 #AARRGGBB；"
                        f"#RGB 简写请展开成 6 位）")
    digits = raw[1:]
    if len(digits) == 6:
        return 0xFF000000 | int(digits, 16)
    return int(digits, 16)


def encode_integer(text: str) -> int:
    """十进制或 ``0x`` 十六进制 → 32 位整型（一律写成 `TYPE_INT_DEC`）。"""
    raw = str(text).strip()
    if not _INTEGER_PATTERN.match(raw):
        raise ArscError(f"integer 写法不合法：{text!r}（示例：42 / -7 / 0x1F）")
    value = int(raw, 16) if raw.lower().lstrip("+-").startswith("0x") else int(raw, 10)
    if value < -(2 ** 31) or value > 2 ** 32 - 1:
        raise ArscError(f"integer 超出 32 位范围：{value}（允许 -2^31 ~ 2^32-1）")
    return value & 0xFFFFFFFF


def encode_bool(text: str) -> int:
    """``true``/``false``（也接受 1/0）→ `TYPE_INT_BOOLEAN` 的 data（0 或 1）。"""
    raw = str(text).strip().lower()
    if raw in ("true", "1"):
        return 1
    if raw in ("false", "0"):
        return 0
    raise ArscError(f"bool 写法不合法：{text!r}（只认 true / false）")


def encode_dimension(text: str) -> tuple[int, int, float]:
    """``12dp`` / ``16sp`` / ``8px`` → ``(Res_value.data, 单位编号, 数值)``。

    按 AOSP 的定点编码：``data = (mantissa << 8) | (radix << 4) | unit``，
    mantissa 24 位、带符号；radix 依次表示 ``23p0`` / ``16p7`` / ``8p15`` / ``0p23``
    （小数位越多、可表示的整数范围越小）。这里从「小数位最少」的 radix 开始试，
    取第一个能把数值表示到 1e-6 相对误差内的，所以 12dp 落在整数 radix、
    12.5dp 落在 8p15、0.1dp 落在 0p23。
    """
    raw = str(text).strip()
    match = _DIMENSION_PATTERN.match(raw)
    if not match:
        raise ArscError(f"dimension 写法不合法：{text!r}（示例：12dp / 16sp / 8px / 12.5dp）")
    number = float(match.group(1))
    unit_name = match.group(2).lower()
    if unit_name not in DIMENSION_UNIT_CODES:
        raise ArscError(f"dimension 单位不认识：{match.group(2)!r}"
                        f"（只认 px / dp / dip / sp / pt / in / mm）")
    unit = DIMENSION_UNIT_CODES[unit_name]
    for radix, fractional_bits in enumerate((0, 7, 15, 23)):
        scaled = number * (1 << fractional_bits)
        mantissa = math.floor(scaled + 0.5) if scaled >= 0 else -math.floor(-scaled + 0.5)
        if not -0x800000 <= mantissa <= 0x7FFFFF:
            continue
        if abs(mantissa / (1 << fractional_bits) - number) <= 1e-6 * max(1.0, abs(number)):
            data = ((mantissa & 0xFFFFFF) << 8) | (radix << 4) | unit
            return data, unit, number
    raise ArscError(f"dimension 数值 {number} 超出 23 位定点可表示范围")


def _as_text(value: Any) -> str:
    """把用户给的值统一成文本（bool 先判，因为 bool 是 int 的子类）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return str(value).strip()


def _normalise_kind(kind: str | None) -> str | None:
    """别名 → 规范类型名；不认识的直接报错，而不是悄悄当成字符串。"""
    if kind is None:
        return None
    key = str(kind).strip().lower()
    if not key:
        return None
    if key not in KIND_ALIASES:
        raise ArscError(f"不支持的 kind：{kind!r}（可选：string / color / integer / bool / dimension）")
    return KIND_ALIASES[key]


def _infer_kind(text: str) -> str:
    """按值的写法猜类型：``#`` → color，数字+单位 → dimension，true/false → bool，数字 → integer。"""
    raw = str(text).strip()
    if _COLOR_PATTERN.match(raw):
        return "color"
    match = _DIMENSION_PATTERN.match(raw)
    if match and match.group(2).lower() in DIMENSION_UNIT_CODES:
        return "dimension"
    if _BOOL_PATTERN.match(raw):
        return "bool"
    if _INTEGER_PATTERN.match(raw):
        return "integer"
    return "string"


def _kind_of_type_name(type_name: str) -> str | None:
    """资源类型名 → 默认写入类型（空条目没给 kind 时用来决定语义）。"""
    lowered = str(type_name).strip().lower()
    if lowered in _STRINGISH_TYPE_NAMES:
        return "string"
    if lowered in ("color", "colour"):
        return "color"
    if lowered in ("integer", "int"):
        return "integer"
    if lowered in ("bool", "boolean"):
        return "bool"
    if lowered in ("dimen", "dimension"):
        return "dimension"
    return None


def _incompatible_message(slot: dict[str, Any], target_kind: str,
                          strings: list[str]) -> str:
    """类型不兼容时的中文原因（要把「当前是什么、为什么不能写」说清楚）。"""
    current = slot["data_type"]
    current_name = VALUE_TYPES.get(current, f"unknown(0x{current:02x})")
    current_text = decode_value(current, slot["raw"] or 0, strings)[0]
    allowed = "、".join(sorted({VALUE_TYPES.get(item, hex(item))
                                for item in WRITABLE_FROM[target_kind]}))
    return (f"{slot['name']}（{slot['res_id']} {slot['config']}）当前是 {current_name}"
            f"（0x{current:02x}，值 {current_text!r}），不能写成 {target_kind}"
            f"（0x{WRITE_KINDS[target_kind]:02x}）：只允许把 {allowed} 写成 {target_kind}。"
            f"改它指向的目标条目才是正确做法")


def _encode_for(kind: str, text: str) -> tuple[int, int]:
    """规范类型名 + 文本 → ``(dataType, data)``；string 只占位（下标在池里另算）。"""
    if kind == "string":
        return 0x03, 0
    if kind == "color":
        return 0x1C, encode_color(text)
    if kind == "integer":
        return 0x10, encode_integer(text)
    if kind == "bool":
        return 0x12, encode_bool(text)
    if kind == "dimension":
        data, _unit, _number = encode_dimension(text)
        return 0x05, data
    raise ArscError(f"不支持的目标类型：{kind}")


# ---------------------------------------------------------------------------
# 写入：结构扫描（带字节偏移；只读，不改现有 parse 的行为）
# ---------------------------------------------------------------------------
def _scan_pool(data: bytes, offset: int) -> dict[str, Any] | None:
    """读一个 ResStringPool 并保留写入需要的元信息（utf8 / styleCount / 位置）。"""
    try:
        pool = read_pool(data, offset)
    except ArscError:
        return None
    return {
        "offset": offset,
        "header": pool["chunk"]["header"],
        "size": pool["chunk"]["size"],
        "strings": pool["strings"],
        "utf8": bool(pool["utf8"]),
        "style_count": pool["style_count"],
    }


def _config_text(data: bytes, chunk_offset: int, header: int,
                 size: int) -> tuple[str, bool]:
    """type chunk 的 `ResTable_config` → ``(人读文本, 是否 default 配置)``。

    「default 配置」按字节判断（除 size 外全零）：只看 `_read_config` 的文本不够——
    一个只设了 screenLayout 的 config 也会被显示成 default。
    """
    text = _read_config(data, chunk_offset + 20, max(0, header - 20))
    if header <= 20:
        return text, True
    try:
        config_size = _u32(data, chunk_offset + 20)
    except struct.error:
        return text, False
    if not 4 <= config_size <= header - 20:
        return text, False
    return text, not any(data[chunk_offset + 24:chunk_offset + 20 + config_size])


def _scan_type_entries(data: bytes, chunk: dict[str, Any], package_name: str,
                       package_id: int, types: list[str],
                       keys: list[str]) -> list[dict[str, Any]]:
    """一个 type chunk → 条目列表（每条带 ``value_offset`` 绝对偏移，供就地改写）。"""
    offset = chunk["offset"]
    header = chunk["header"]
    size = chunk["size"]
    type_id = chunk["type_id"]
    type_name = types[type_id - 1] if 0 < type_id <= len(types) else f"type{type_id}"
    count = chunk["entry_count"]
    entries_start = chunk["entries_start"]
    slots: list[dict[str, Any]] = []
    if chunk["flags"] & (TYPE_FLAG_SPARSE | TYPE_FLAG_OFFSET16):
        return slots                       # sparse/offset16 的偏移表不是 uint32 数组，不硬猜
    base = offset + header
    for index in range(count):
        if base + 4 * index + 4 > len(data):
            break
        entry_offset = _u32(data, base + 4 * index)
        if entry_offset == NO_ENTRY:
            continue
        position = offset + entries_start + entry_offset
        if position + 8 > len(data):
            continue
        entry_size, entry_flags = struct.unpack_from("<HH", data, position)
        key_index = _u32(data, position + 4)
        key_name = keys[key_index] if 0 <= key_index < len(keys) else f"key{key_index}"
        slot: dict[str, Any] = {
            "package": package_name,
            "package_id": package_id,
            "type_id": type_id,
            "type_name": type_name,
            "key": key_name,
            "name": f"{type_name}/{key_name}",
            "index": index,
            "res_id": f"0x{package_id:02x}{type_id:02x}{index:04x}",
            "config": chunk["config"],
            "config_default": chunk["config_default"],
            "chunk_offset": offset,
            "entry_offset": position,
            "entry_size": entry_size,
            "entry_flags": entry_flags,
            "complex": bool(entry_flags & ENTRY_FLAG_COMPLEX),
            "value_offset": None,
            "data_type": None,
            "raw": None,
        }
        if slot["complex"]:
            slots.append(slot)
            continue
        value_offset = position + entry_size
        if value_offset + 8 > len(data):
            continue
        _vsize, _res0, data_type, raw = struct.unpack_from("<HBBI", data, value_offset)
        slot.update({"value_offset": value_offset, "data_type": data_type, "raw": raw})
        slots.append(slot)
    return slots


def _scan_package(data: bytes, offset: int, header: int,
                  size: int) -> dict[str, Any]:
    """一个 ResTable_package → ``{id, name, types, keys, chunks, entries, ...}``。"""
    package_id = _u32(data, offset + 8)
    raw_name = data[offset + 12:offset + 12 + 256]
    name = raw_name.decode("utf-16-le", "replace").split("\x00")[0]
    type_rel, last_public_type, key_rel, last_public_key = struct.unpack_from(
        "<IIII", data, offset + 12 + 256)
    type_pool = _scan_pool(data, offset + type_rel) if type_rel else None
    key_pool = _scan_pool(data, offset + key_rel) if key_rel else None
    types = type_pool["strings"] if type_pool else []
    keys = key_pool["strings"] if key_pool else []

    package: dict[str, Any] = {
        "offset": offset, "header": header, "size": size, "id": package_id,
        "name": name,
        "type_rel": type_rel, "key_rel": key_rel,
        "last_public_type": last_public_type, "last_public_key": last_public_key,
        "type_pool": type_pool, "key_pool": key_pool,
        "types": types, "keys": keys,
        "chunks": [], "entries": [], "unsupported_chunks": [],
    }
    cursor = offset + header
    end = offset + size
    while cursor + 8 <= end:
        kind, chunk_header, chunk_size = _chunk(data, cursor)
        chunk: dict[str, Any] = {
            "offset": cursor, "header": chunk_header, "size": chunk_size, "kind": kind,
        }
        if kind == RES_TABLE_TYPE_TYPE:
            chunk.update(
                type_id=data[cursor + 8],
                flags=data[cursor + 9],
                entry_count=_u32(data, cursor + 12),
                entries_start=_u32(data, cursor + 16),
            )
            chunk["config"], chunk["config_default"] = _config_text(
                data, cursor, chunk_header, chunk_size)
            if chunk["flags"] & (TYPE_FLAG_SPARSE | TYPE_FLAG_OFFSET16):
                package["unsupported_chunks"].append(
                    {"type_id": chunk["type_id"], "flags": chunk["flags"],
                     "reason": "sparse/offset16 编码"})
            package["entries"].extend(
                _scan_type_entries(data, chunk, name, package_id, types, keys))
        elif kind == RES_TABLE_TYPE_SPEC_TYPE:
            chunk.update(type_id=data[cursor + 8], flags=data[cursor + 9],
                         entry_count=_u32(data, cursor + 12))
        package["chunks"].append(chunk)
        if chunk_size == 0:
            break
        cursor += chunk_size
    return package


def _scan_table(data: bytes) -> dict[str, Any]:
    """整表扫描（含字节偏移），供三个写入入口使用；结构不合法时抛 `ArscError`。"""
    if len(data) < 12:
        raise ArscError(f"数据太短（{len(data)} 字节），不像 resources.arsc")
    leading = _u16(data, 0)
    if leading != RES_TABLE_TYPE:
        raise ArscError(f"不是 resources.arsc：type=0x{leading:04x}"
                        f"（前 2 字节应为 02 00）")
    _kind, header, size = _chunk(data, 0)
    table: dict[str, Any] = {
        "header": header, "size": size, "package_count": _u32(data, 8),
        "pool": None, "packages": [],
    }
    offset = header
    while offset + 8 <= min(size, len(data)):
        kind, chunk_header, chunk_size = _chunk(data, offset)
        if kind == RES_STRING_POOL_TYPE and table["pool"] is None:
            table["pool"] = _scan_pool(data, offset)
        elif kind == RES_TABLE_PACKAGE_TYPE:
            table["packages"].append(
                _scan_package(data, offset, chunk_header, chunk_size))
        offset += chunk_size
    if table["pool"] is None:
        raise ArscError("没找到全局字符串池（ResTable 的第一个子 chunk 应是 ResStringPool）")
    if not table["packages"]:
        raise ArscError("没找到 package chunk（type=0x0200）")
    return table


def _find_slots(table: dict[str, Any], key: str) -> tuple[list[dict[str, Any]], str]:
    """``type/key``（或裸 key，按 string 处理）→ 匹配到的条目槽位列表。"""
    target = str(key or "").strip()
    if not target:
        raise ArscError("key 不能为空（示例：string/app_name）")
    if "/" not in target:
        target = f"string/{target}"
    slots: list[dict[str, Any]] = []
    for package in table["packages"]:
        slots.extend(slot for slot in package["entries"]
                     if slot["name"].lower() == target.lower())
    if not slots:
        available: list[str] = []
        for package in table["packages"]:
            available.extend(slot["name"] for slot in package["entries"])
        hint = "、".join(sorted(set(available))[:8])
        unsupported = sum(len(package["unsupported_chunks"]) for package in table["packages"])
        extra = f"；另有 {unsupported} 个 sparse/offset16 type 块读不出条目" if unsupported else ""
        raise ArscError(f"没找到条目 {target}{extra}；可用条目前几个：{hint or '（空表）'}。"
                        f"先用 sub=apk-arsc-find query=… 查一下")
    packages = {slot["package"] for slot in slots}
    if len(packages) > 1:
        raise ArscError(f"{target} 在多个 package 里都有（{', '.join(sorted(packages))}），"
                        f"本工具一次只改一个包；请先拆包或用 apktool")
    return slots, target


def _decide_kind(text: str, slot: dict[str, Any],
                 wanted: str | None) -> str:
    """决定「这一条要按哪个类型写」。

    优先级：显式 ``kind`` > 当前类型（同类就照旧）> 值的写法（string 条目例外：
    文本条目永远按字符串写，``"42"``/``"12dp"`` 就是字面文本，不是要改成整数）。
    """
    if slot["complex"]:
        raise ArscError(
            f"{slot['name']}（{slot['res_id']}）是 bag/style（complex）条目，值是一张 map，"
            f"本工具不写 bag 内容；要改样式请用 apktool")
    if wanted is not None:
        return wanted
    current = slot["data_type"]
    current_kind = _KIND_OF_DATA_TYPE.get(current)
    candidate = _infer_kind(text)
    if current_kind is None:               # float/fraction/未知类型：交给兼容性检查拒绝
        return candidate
    if current_kind == "null":
        return _kind_of_type_name(slot["type_name"]) or candidate
    if candidate == current_kind:
        return current_kind
    # 当前就是 color/dimension 时，写法「像但不合法」（#abc、12em）也按原类型走：
    # 让 encode_* 报「写法不合法」，比报「color 不能写成 string」更能指向真正的问题
    if current_kind == "color" and text.strip().startswith("#"):
        return "color"
    if current_kind == "dimension" and _DIMENSION_PATTERN.match(text.strip()):
        return "dimension"
    if current_kind == "string":
        return "string"
    if current_kind == "bool" and candidate == "integer" and text.strip() in ("0", "1"):
        return "bool"
    return candidate


# ---------------------------------------------------------------------------
# 写入：chunk 重建（typeSpec / type / package / 表）
# ---------------------------------------------------------------------------
def _rebuild_type_spec(data: bytes, spec: dict[str, Any], new_count: int) -> bytes:
    """typeSpec 追加一个 flags 槽位（新条目 flags=0，不带 PUBLIC 标记）。"""
    raw = data[spec["offset"]:spec["offset"] + spec["size"]]
    _kind, header, _size = _chunk(raw, 0)
    flags_len = 4 * spec["entry_count"]
    body = bytes(raw[header:header + flags_len]) + struct.pack("<I", 0)
    total = _pad4(header + len(body))
    out = bytearray(struct.pack("<HHI", RES_TABLE_TYPE_SPEC_TYPE, header, total))
    out += raw[8:12]                        # typeId / res0 / res1
    out += struct.pack("<I", new_count)
    out += body
    if len(out) < total:
        out += b"\x00" * (total - len(out))
    return bytes(out)


def _append_entry_to_type(data: bytes, chunk: dict[str, Any], key_index: int,
                          string_index: int) -> dict[str, Any]:
    """在 type chunk 末尾追加一条 ``ResTable_entry{8} + Res_value{8}``（字符串值）。

    三个必须同步改的字段：``entryCount``、``entriesStart``（偏移数组多 4 字节，
    条目区整体后移）、以及偏移数组本身（新条目 offset = 原条目区长度）。
    原条目区字节原样保留，所以旧条目的偏移仍然有效。
    """
    raw = data[chunk["offset"]:chunk["offset"] + chunk["size"]]
    _kind, header, size = _chunk(raw, 0)
    count = chunk["entry_count"]
    entries_start = chunk["entries_start"]
    offsets = [_u32(raw, header + 4 * index) for index in range(count)]
    blob = raw[entries_start:size]
    entry = struct.pack("<HHI", 8, 0, key_index) + struct.pack("<HBBI", 8, 0, 0x03, string_index)
    align = 8 if entries_start % 8 == 0 else 4   # 跟随原块的条目区对齐习惯
    new_start = _align_up(header + 4 * (count + 1), align)
    new_offset = len(blob)
    body = blob + entry
    total = _pad4(new_start + len(body))
    out = bytearray(struct.pack("<HHI", RES_TABLE_TYPE_TYPE, header, total))
    head = bytearray(raw[8:header])
    struct.pack_into("<I", head, 4, count + 1)      # entryCount
    struct.pack_into("<I", head, 8, new_start)      # entriesStart
    out += head
    for value in offsets + [new_offset]:
        out += struct.pack("<I", value)
    out += b"\x00" * (new_start - len(out))         # 偏移数组与条目区之间的对齐填充
    out += body
    if len(out) < total:
        out += b"\x00" * (total - len(out))
    return {"bytes": bytes(out), "entry_count": count + 1,
            "entries_start": new_start, "entry_offset": new_offset}


def _assemble_package(data: bytes, package: dict[str, Any],
                      replaced: dict[int, bytes],
                      key_pool_bytes: bytes | None = None) -> bytes:
    """重建 package：header → typeStrings → keyStrings → 其它 chunk（保持原顺序）。

    两个子池的偏移是**相对 package 起点**的，重排后必须回写 header 里的 typeStrings /
    keyStrings 字段；chunk 之间的相对位置没有别的引用者，所以可以安全地往前挪。
    """
    header_size = package["header"]
    header_raw = bytearray(data[package["offset"]:package["offset"] + header_size])
    type_pool = package["type_pool"]
    type_raw = (data[type_pool["offset"]:type_pool["offset"] + type_pool["size"]]
                if type_pool else b"")
    if key_pool_bytes is not None:
        key_raw = key_pool_bytes
    elif package["key_pool"]:
        key_pool = package["key_pool"]
        key_raw = data[key_pool["offset"]:key_pool["offset"] + key_pool["size"]]
    else:
        key_raw = b""
    if len(header_raw) >= 12 + 256 + 16:
        struct.pack_into("<I", header_raw, 12 + 256, header_size)
        struct.pack_into("<I", header_raw, 12 + 256 + 8, header_size + len(type_raw))
    parts = [bytes(header_raw), type_raw, key_raw]
    for chunk in package["chunks"]:
        start, size = chunk["offset"], chunk["size"]
        parts.append(replaced.get(start, data[start:start + size]))
    body = b"".join(parts)
    total = _pad4(len(body))
    out = bytearray(body)
    if total > len(out):
        out += b"\x00" * (total - len(out))
    struct.pack_into("<I", out, 4, total)   # 覆盖 ResChunk_header.size
    return bytes(out)


def _splice_table(data: bytes, offset: int, old_size: int, new_chunk: bytes,
                  table: dict[str, Any]) -> bytes:
    """把 ``[offset, offset+old_size)`` 换掉并同步 ResTable_header.size。"""
    out = bytearray()
    out += data[:offset]
    out += new_chunk
    out += data[offset + old_size:]
    new_size = table["size"] + (len(new_chunk) - old_size)
    if new_size > len(out):                # 不该发生；发生了说明拼接写错了
        raise ArscError(f"重建后长度对不上：header.size={new_size} > 实际 {len(out)}")
    struct.pack_into("<I", out, 4, new_size)
    return bytes(out)


def _rewrite_pool(data: bytes, replacements: dict[int, str],
                  append: str | None) -> tuple[bytes, int | None]:
    """重建全局字符串池：替换若干下标 + （可选）追加一个字符串（去重）。

    返回 ``(新表字节, 追加得到的下标)``；现有下标顺序不变，所以 package 内所有引用仍有效。
    """
    table = _scan_table(data)
    pool = table["pool"]
    if pool["style_count"]:
        raise ArscError("全局字符串池带 style（styleCount>0），重建会破坏样式索引；"
                        "本工具不处理（请用 apktool）")
    strings = list(pool["strings"])
    for index, text in replacements.items():
        if index < 0 or index >= len(strings):
            raise ArscError(f"字符串下标越界：{index}（池大小 {len(strings)}）")
        strings[index] = text
    appended: int | None = None
    if append is not None:
        if append in strings:
            appended = strings.index(append)
        else:
            appended = len(strings)
            strings.append(append)
    pool_bytes = build_pool(strings, utf8=bool(pool["utf8"]))
    return _splice_table(data, pool["offset"], pool["size"], pool_bytes, table), appended


def _pick_string_chunk(table: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """找「可以用来追加字符串条目」的 type 块：类型名必须是 string，且是 default 配置。"""
    for package in table["packages"]:
        type_ids = [index + 1 for index, name in enumerate(package["types"])
                    if name == "string"]
        for type_id in type_ids:
            for chunk in package["chunks"]:
                if chunk["kind"] != RES_TABLE_TYPE_TYPE or chunk["type_id"] != type_id:
                    continue
                if not chunk["config_default"]:
                    continue
                return package, chunk
    return None


def _auto_key_name(keys: list[str], entry_index: int) -> str:
    """没给 name 时生成一个不冲突的 key（``dah_string_<下标>``）。"""
    name = f"dah_string_{entry_index}"
    suffix = 1
    while name in keys:
        suffix += 1
        name = f"dah_string_{entry_index}_{suffix}"
    return name


def _result(*, ok: bool, changed: list[str], dry_run: bool, note: str,
            **extra: Any) -> dict[str, Any]:
    """统一返回值：``{ok, changed, dry_run, note}`` + 额外字段（如 arsc/output/error）。"""
    payload: dict[str, Any] = {"ok": ok, "changed": changed,
                               "dry_run": dry_run, "note": note}
    payload.update(extra)
    return payload


def _load_source(path_or_bytes: Any) -> tuple[bytes, Path | None]:
    """第一个参数是 bytes（内存表）或路径（读文件）；其它类型诚实报错。"""
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        return bytes(path_or_bytes), None
    try:
        path = Path(path_or_bytes)
    except TypeError as exc:
        raise ArscError(f"第一个参数要传 bytes 或文件路径，收到 "
                        f"{type(path_or_bytes).__name__}") from exc
    if path.is_dir():
        raise ArscError(f"这是目录不是 resources.arsc：{path}")
    if not path.exists():
        raise ArscError(f"读不到文件：{path}")
    return path.read_bytes(), path


def _emit_output(new_bytes: bytes, src_path: Path | None, out: Any,
                 dry_run: bool) -> tuple[str | None, str]:
    """按「dry_run 不写 / out 优先 / 否则原地」的规则落盘，返回 ``(写到的路径, 说明)``。"""
    target = Path(out) if out else src_path
    if dry_run:
        return None, "dry-run：只算了新表，没有写任何文件"
    if target is None:
        return None, "输入是内存字节且没给 out：新表只在返回值的 arsc 里，未落盘"
    try:
        target.write_bytes(new_bytes)
    except OSError as exc:
        raise ArscError(f"写不进 {target}：{exc}") from exc
    return str(target), f"已写入 {target}"


def _verify_write(before: bytes, after: bytes,
                  expect: dict[tuple[str, str, str], str],
                  allowed_string_indices: frozenset[int] = frozenset(),
                  extra_entries: int = 0) -> str | None:
    """改完自检：能重新解析、条目数对、目标值对、其它条目逐个不变。返回问题描述或 None。

    这是「不要写坏」的最后一道闸：任何一项不符就不落盘。
    """
    try:
        old_entries = parse(before, max_entries=100000)["entries"]
        new_entries = parse(after, max_entries=100000)["entries"]
    except Exception as exc:  # noqa: BLE001 —— 重建后的表连解析都过不了，必须当成错误
        return f"重建后无法解析：{type(exc).__name__}: {exc}"
    if len(new_entries) != len(old_entries) + extra_entries:
        return (f"条目数从 {len(old_entries)} 变成 {len(new_entries)}"
                f"（预期 {len(old_entries) + extra_entries}）")
    buckets: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for item in new_entries:
        buckets.setdefault(
            (item["package"], item["res_id"], item["config"], item["name"]), []).append(item)
    for item in old_entries:
        identity = (item["package"], item["res_id"], item["config"], item["name"])
        bucket = buckets.get(identity)
        if not bucket:
            return f"条目 {item['name']}（{item['res_id']} {item['config']}）在新表里找不到"
        fresh = bucket.pop(0)
        target_key = (item["package"], item["res_id"], item["config"])
        if target_key in expect:
            if str(fresh["value"]) != expect[target_key]:
                return (f"{item['name']} 写入后读回 {fresh['value']!r}，"
                        f"与预期 {expect[target_key]!r} 不一致")
            continue
        if str(fresh["value"]) != str(item["value"]) and not (
                item["data_type"] == "string" and item["raw"] in allowed_string_indices):
            return (f"没打算改的 {item['name']}（{item['res_id']} {item['config']}）"
                    f"值从 {item['value']!r} 变成 {fresh['value']!r}")
    return None


def _slot_old_text(slot: dict[str, Any], strings: list[str]) -> str:
    """条目当前值的可读文本（complex / 空值都覆盖）。"""
    if slot["complex"]:
        return "<bag>"
    return decode_value(slot["data_type"], slot["raw"] or 0, strings)[0]


# ---------------------------------------------------------------------------
# 写入：高层入口
# ---------------------------------------------------------------------------
def patch_value(path_or_bytes: Any, key: str, value: Any, out: Any = None, *,
                dry_run: bool = False, kind: str | None = None) -> dict[str, Any]:
    """改**既有条目**的值，返回 ``{ok, changed, dry_run, note, arsc?, output?, error?}``。

    支持五类（``kind`` 可显式指定，不指定就按值的写法 + 条目当前类型推断）：

    ============  ====================================================  ==================
    类型           写法                                                   写入的 Res_value
    ============  ====================================================  ==================
    ``string``    ``Folia Pro``（任意文本）                              dataType=0x03
    ``color``     ``#RRGGBB`` / ``#AARRGGBB``                            dataType=0x1C（ARGB8）
    ``integer``   ``42`` / ``-7`` / ``0x1F``                             dataType=0x10
    ``bool``      ``true`` / ``false``                                  dataType=0x12
    ``dimension`` ``12dp`` / ``16sp`` / ``8px`` / ``12.5dp``             dataType=0x05
    ============  ====================================================  ==================

    **类型不兼容会拒绝**（不是尽力而为）：例如往 reference（``@0x7f…``）条目写 dimension、
    往 bag/style 条目写值，都会返回 ``ok=False`` 并说明当前类型与允许的前置类型，文件一个
    字节都不动。同一名字有多个 config 变体时**逐条写入**，任一条不兼容就整体拒绝。

    参数：``path_or_bytes`` 是 bytes（内存表）或路径；``out`` 只有输入是路径时才有意义
    （缺省=原地覆盖）；``dry_run=True`` 只算不写。
    """
    dry_run = bool(dry_run)
    changed: list[str] = []
    try:
        source_bytes, source_path = _load_source(path_or_bytes)
        text = _as_text(value)
        table = _scan_table(source_bytes)
        slots, target_name = _find_slots(table, key)
        wanted = _normalise_kind(kind)
        chosen = [_decide_kind(text, slot, wanted) for slot in slots]
        if len(set(chosen)) > 1:
            variants = "、".join(f"{slot['config']}={slot_kind}"
                                for slot, slot_kind in zip(slots, chosen))
            raise ArscError(f"{target_name} 的多个 config 变体当前类型不一致（{variants}），"
                            f"一次写入会写出混乱语义；请用 apktool 或先分别处理")
        target_kind = chosen[0]
        for slot in slots:
            if slot["data_type"] not in WRITABLE_FROM[target_kind]:
                raise ArscError(_incompatible_message(slot, target_kind,
                                                      table["pool"]["strings"]))
        data_type, data = _encode_for(target_kind, text)

        allowed: frozenset[int] = frozenset()
        if target_kind == "string":
            replacements = {int(slot["raw"]): text for slot in slots
                            if slot["data_type"] == 0x03}
            needs_append = any(slot["data_type"] == 0x00 for slot in slots)
            new_bytes, appended = _rewrite_pool(
                source_bytes, replacements, text if needs_append else None)
            fresh_table = _scan_table(new_bytes)
            fresh_slots, _ = _find_slots(fresh_table, target_name)
            buffer = bytearray(new_bytes)
            patched_null = 0
            for slot in fresh_slots:
                if slot["data_type"] == 0x00 and appended is not None:
                    struct.pack_into("<HBBI", buffer, slot["value_offset"], 8, 0, 0x03, appended)
                    patched_null += 1
            new_bytes = bytes(buffer)
            allowed = frozenset(replacements) | (
                frozenset({appended}) if appended is not None else frozenset())
            expect_text = text
            if patched_null:
                changed.append(f"{target_name}：{patched_null} 个空条目指向全局池 "
                               f"#{appended}")
        else:
            buffer = bytearray(source_bytes)
            for slot in slots:
                struct.pack_into("<HBBI", buffer, slot["value_offset"], 8, 0, data_type, data)
            new_bytes = bytes(buffer)
            strings = table["pool"]["strings"]
            expect_text = decode_value(data_type, data, strings)[0]

        expect = {(slot["package"], slot["res_id"], slot["config"]): expect_text
                  for slot in slots}
        problem = _verify_write(source_bytes, new_bytes, expect, allowed)
        if problem:
            raise ArscError(f"自检未通过（未写入）：{problem}")

        for slot in slots:
            old_text = _slot_old_text(slot, table["pool"]["strings"])
            changed.append(f"{slot['name']}（{slot['res_id']} {slot['config']}）："
                           f"{old_text!r} → {expect_text!r}")
        note = (f"已改 {len(slots)} 条（{target_kind} → dataType=0x"
                f"{WRITE_KINDS[target_kind]:02x}）；整表重新解析通过，其它条目值未变")
        if target_kind == "string" and replacements:
            # 同一个池下标可能被多条引用（Android 会去重），必须把连带影响说出来
            after_table = _scan_table(new_bytes)
            affected = sorted({slot["name"]
                               for package in after_table["packages"]
                               for slot in package["entries"]
                               if slot["data_type"] == 0x03
                               and slot["raw"] in replacements
                               and slot["name"] != target_name})
            if affected:
                note += (f"；注意池下标 {sorted(replacements)} 被共享，"
                         f"这些条目也一起变了：{'、'.join(affected)}")
        if len(slots) > 1:
            configs = "、".join(sorted({slot["config"] for slot in slots}))
            note += f"；本次跨 {len(slots)} 个 config 变体写入（{configs}）"
        output, write_note = _emit_output(new_bytes, source_path, out, dry_run)
        return _result(ok=True, changed=changed, dry_run=dry_run,
                       note=f"{note}；{write_note}", arsc=new_bytes,
                       output=output, kind=target_kind, data_type=data_type, data=data)
    except ArscError as exc:
        return _result(ok=False, changed=[], dry_run=dry_run,
                       note="未改动任何字节", error=str(exc))
    except Exception as exc:  # noqa: BLE001 —— 约定：异常不穿透，一律 ok=False
        return _result(ok=False, changed=[], dry_run=dry_run, note="未改动任何字节",
                       error=f"处理失败：{type(exc).__name__}: {exc}")


def add_string(path_or_bytes: Any, value: Any, *, name: str | None = None,
               out: Any = None, dry_run: bool = False) -> dict[str, Any]:
    """在 ``string`` 类型的 default config 块里**追加**一条字符串条目。

    重建内容：全局字符串池（新值去重后追加）→ keyStrings（新 key 追加）→ 目标 typeSpec
    （``entryCount+1``，新 flags=0）→ 目标 type 块（``entryCount+1``、``entriesStart`` 后移
    4 字节、偏移数组追加新条目、条目区追加 ``entry+Res_value``）→ package（回写两个子池的
    相对偏移、更新 ``size``）→ 表头 ``size``。

    ``entriesStart`` 是显式字段，重建时取「偏移数组之后、4 字节对齐」的位置；原块的条目区
    若是 8 字节对齐的，新块沿用这个习惯（多 4 字节填充，格式合法，读表靠 offsets 不靠步长）。

    ``name`` 给 key 名（缺省自动生成 ``dah_string_<下标>``）；``name`` 已存在时拒绝——
    要改值请用 `patch_value`。返回 ``{ok, changed, dry_run, note, arsc?, output?, entry?}``。

    **边界**：只追加到已存在的 ``string`` 类型 default 块；不新建类型（typeStrings）、
    不新建 config 变体；sparse/offset16 编码的块不追加。
    """
    dry_run = bool(dry_run)
    changed: list[str] = []
    try:
        source_bytes, source_path = _load_source(path_or_bytes)
        text = _as_text(value)
        table = _scan_table(source_bytes)
        pool = table["pool"]
        if pool["style_count"]:
            raise ArscError("全局字符串池带 style（styleCount>0），重建会破坏样式索引；"
                            "本工具不处理（请用 apktool）")
        picked = _pick_string_chunk(table)
        if picked is None:
            raise ArscError("这份表里没有可追加的目标：需要已存在 string 类型的 default config "
                            "块；新建类型或新建 config 变体本工具不支持")
        package, chunk = picked
        if chunk["flags"] & (TYPE_FLAG_SPARSE | TYPE_FLAG_OFFSET16):
            raise ArscError("string 类型的这个块用 sparse/offset16 编码（Android 8+/14+），"
                            "追加 offset 表不安全，本工具不处理")
        entry_index = chunk["entry_count"]
        if entry_index > 0xFFFF:
            raise ArscError(f"string 类型已有 {entry_index} 条，res_id 的 entry 段只有 16 位"
                            f"（0xpptteeee），再追加表达不了；这种情况请用 apktool")

        keys = list(package["keys"])
        name_text = str(name).strip() if name is not None else ""
        if not name_text:
            name_text = _auto_key_name(keys, entry_index)
        duplicate = [slot for slot in package["entries"]
                     if slot["name"].lower() == f"string/{name_text}".lower()]
        if duplicate:
            raise ArscError(f"条目 string/{name_text} 已存在（{len(duplicate)} 个 config 变体），"
                            f"要改值请用 patch_value")
        key_note = ""
        key_pool_bytes: bytes | None = None
        if name_text in keys:
            key_index = keys.index(name_text)
            key_note = f"复用 keyStrings #{key_index}（其它类型已有同名 key）"
        else:
            key_pool = package["key_pool"]
            if key_pool and key_pool["style_count"]:
                raise ArscError("keyStrings 池带 style，重建会破坏样式索引；本工具不处理")
            key_index = len(keys)
            key_pool_bytes = build_pool(keys + [name_text],
                                        utf8=bool(key_pool["utf8"]) if key_pool else True)
            key_note = f"keyStrings 追加 #{key_index}"

        strings = list(pool["strings"])
        if text in strings:
            string_index = strings.index(text)
            string_note = f"复用全局池 #{string_index}（去重）"
            current, table_now = source_bytes, table
        else:
            string_index = len(strings)
            pool_bytes = build_pool(strings + [text], utf8=bool(pool["utf8"]))
            current = _splice_table(source_bytes, pool["offset"], pool["size"],
                                    pool_bytes, table)
            table_now = _scan_table(current)
            string_note = f"全局池追加 #{string_index}"

        package_now, chunk_now = _pick_string_chunk(table_now) or (None, None)
        if package_now is None or chunk_now is None or \
                chunk_now["entry_count"] != entry_index or \
                chunk_now["type_id"] != chunk["type_id"]:
            raise ArscError("重建全局池后找不到原来的 string 块（内部状态不一致，未写入）")

        appended = _append_entry_to_type(current, chunk_now, key_index, string_index)
        replaced = {chunk_now["offset"]: appended["bytes"]}
        spec_counts: list[int] = []
        for spec in package_now["chunks"]:
            if spec["kind"] != RES_TABLE_TYPE_SPEC_TYPE or \
                    spec["type_id"] != chunk_now["type_id"]:
                continue
            new_count = max(spec["entry_count"] + 1, entry_index + 1)
            replaced[spec["offset"]] = _rebuild_type_spec(current, spec, new_count)
            spec_counts.append(new_count)
        reassembled = _assemble_package(current, package_now, replaced,
                                        key_pool_bytes=key_pool_bytes)
        new_bytes = _splice_table(current, package_now["offset"], package_now["size"],
                                  reassembled, table_now)

        new_res_id = f"0x{package_now['id']:02x}{chunk_now['type_id']:02x}{entry_index:04x}"
        expect = {(package_now["name"], new_res_id, chunk_now["config"]): text}
        problem = _verify_write(source_bytes, new_bytes, expect, extra_entries=1)
        if problem:
            raise ArscError(f"自检未通过（未写入）：{problem}")
        fresh = _scan_table(new_bytes)
        found = [slot for slot in fresh["packages"][0]["entries"]
                 if slot["res_id"] == new_res_id]
        if not found or _slot_old_text(found[0], fresh["pool"]["strings"]) != text:
            raise ArscError("自检未通过（未写入）：新条目写完后查不回原值")

        changed.append(f"新增 string/{name_text}（{new_res_id} {chunk_now['config']}）："
                       f"{text!r}")
        spec_note = (f"typeSpec.entryCount → {spec_counts[0]}" if spec_counts
                     else "未找到对应 typeSpec（未更新）")
        note = (f"在 {package_now['name']} 的 string/default 块追加第 {entry_index} 条；"
                f"{string_note}；{key_note}；{spec_note}；type 块 entryCount "
                f"{entry_index} → {appended['entry_count']}、entriesStart "
                f"{chunk_now['entries_start']} → {appended['entries_start']}；"
                f"其它 chunk 与其它 config 变体未改动")
        output, write_note = _emit_output(new_bytes, source_path, out, dry_run)
        return _result(ok=True, changed=changed, dry_run=dry_run,
                       note=f"{note}；{write_note}", arsc=new_bytes, output=output,
                       entry={"name": f"string/{name_text}", "res_id": new_res_id,
                              "config": chunk_now["config"], "value": text,
                              "key_index": key_index, "string_index": string_index})
    except ArscError as exc:
        return _result(ok=False, changed=[], dry_run=dry_run,
                       note="未改动任何字节", error=str(exc))
    except Exception as exc:  # noqa: BLE001 —— 约定：异常不穿透，一律 ok=False
        return _result(ok=False, changed=[], dry_run=dry_run, note="未改动任何字节",
                       error=f"处理失败：{type(exc).__name__}: {exc}")


def remove_string(path_or_bytes: Any, key: str, out: Any = None, *,
                  dry_run: bool = False) -> dict[str, Any]:
    """把字符串条目的值**置空**（`TYPE_NULL`，data=0），保留条目占位。

    **这是置空，不是压缩**：`entryCount`、`entriesStart`、偏移数组、typeSpec 全都不动，
    条目总数不变，被点名的条目只是变成一个空值（Android 侧读出来是「未定义」）。
    不压缩是因为删一条要重排后面所有 offset、还要回填 config 变体，风险远大于收益。

    ``Res_value`` 是定长 8 字节，所以在原位置直接覆盖即可；全局池里的旧字符串**不回收**
    （可能被别的条目共享，删了会连带清空别人），它会变成孤儿但仍能正常解析。
    """
    dry_run = bool(dry_run)
    changed: list[str] = []
    try:
        source_bytes, source_path = _load_source(path_or_bytes)
        table = _scan_table(source_bytes)
        slots, _target_name = _find_slots(table, key)
        for slot in slots:
            if slot["complex"]:
                raise ArscError(f"{slot['name']} 是 bag/style（complex）条目，没有 Res_value "
                                f"可置空；本工具不处理")
            if slot["data_type"] not in (0x03, 0x00):
                raise ArscError(f"{slot['name']} 当前是 "
                                f"{VALUE_TYPES.get(slot['data_type'], '?')}，不是字符串条目；"
                                f"remove_string 只把字符串值置空")
        buffer = bytearray(source_bytes)
        for slot in slots:
            struct.pack_into("<HBBI", buffer, slot["value_offset"], 8, 0, 0x00, 0)
        new_bytes = bytes(buffer)
        expect = {(slot["package"], slot["res_id"], slot["config"]): "null" for slot in slots}
        problem = _verify_write(source_bytes, new_bytes, expect)
        if problem:
            raise ArscError(f"自检未通过（未写入）：{problem}")
        for slot in slots:
            changed.append(f"{slot['name']}（{slot['res_id']} {slot['config']}）："
                           f"{_slot_old_text(slot, table['pool']['strings'])!r} → null")
        entry_count = sum(len(package["entries"]) for package in table["packages"])
        note = (f"已把 {len(slots)} 条的 Res_value 置为 TYPE_NULL（data=0）："
                f"这是「置空」不是「压缩」——条目数不变（仍为 {entry_count} 条），"
                f"entryCount / entriesStart / 偏移数组 / typeSpec 全部未改；"
                f"旧字符串留在全局池里（孤儿，不影响解析）")
        output, write_note = _emit_output(new_bytes, source_path, out, dry_run)
        return _result(ok=True, changed=changed, dry_run=dry_run,
                       note=f"{note}；{write_note}", arsc=new_bytes, output=output)
    except ArscError as exc:
        return _result(ok=False, changed=[], dry_run=dry_run,
                       note="未改动任何字节", error=str(exc))
    except Exception as exc:  # noqa: BLE001 —— 约定：异常不穿透，一律 ok=False
        return _result(ok=False, changed=[], dry_run=dry_run, note="未改动任何字节",
                       error=f"处理失败：{type(exc).__name__}: {exc}")


def describe() -> dict[str, Any]:
    """能力与边界（供 `capabilities()` 汇总）。"""
    return {
        "read": ["summarize", "parse", "find", "resolve_string_index"],
        "write": ["patch_string", "patch_value", "add_string", "remove_string"],
        "write_kinds": sorted(WRITE_KINDS),
        "value_types": sorted(VALUE_TYPES.values()),
        "limits": [
            "只改既有条目的值（patch_value/patch_string），reference/bag 拒绝写入",
            "add_string 只追加到已存在的 string 类型 default 块：不新建类型、不新建 config 变体",
            "remove_string 是置空（TYPE_NULL）不是压缩：条目数与偏移表不变",
            "相同字符串共享一个池下标，改动会影响所有引用者（patch 会列出）",
            "带 style 的池不重建（会破坏样式索引）",
            "sparse entry（FLAG_SPARSE）/ FLAG_OFFSET16 不读取也不写入",
            "不解析 bag/style 的 map 内容，只报数量",
        ],
        "suffixes": sorted({".arsc"}),
        "note": str(PurePosixPath("resources.arsc")),
    }
