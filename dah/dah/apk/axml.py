"""dah/apk/axml.py — Android 二进制 XML（AXML）解码与编码，纯 stdlib。

AXML 是 ``aapt`` 编译 XML 后的容器格式，结构是一串 chunk：

    RES_XML_TYPE ─┬─ RES_STRING_POOL_TYPE       字符串池（UTF-8 或 UTF-16LE 两套长度前缀）
                  ├─ RES_XML_RESOURCE_MAP_TYPE  字符串下标 → 资源 id（属性名靠它对应 android:xxx）
                  ├─ RES_XML_START_NAMESPACE    命名空间（xmlns）
                  ├─ RES_XML_START_ELEMENT      元素 + 属性（每条属性 20 字节，带 typedValue）
                  ├─ RES_XML_CDATA              文本节点
                  ├─ RES_XML_END_ELEMENT
                  └─ RES_XML_END_NAMESPACE

解码：把 typedValue 转成可读文本（string / int 十进制与十六进制 / boolean / reference
``@0x7f010001`` / color ``#AARRGGBB`` / dimension ``16dp`` / fraction ``50%`` / float）；
属性名优先取字符串池，池里为空时如实显示 ``attr_0xXXXXXXXX``（不猜）。

编码：``xml.etree`` 解析文本 → 重建字符串池 + 资源映射 + 各 chunk。
``encode(text, template=原 AXML 字节)`` 会复用模板里的**资源 id 映射**——这点很关键：
Android 解析 AndroidManifest 时按资源 id 匹配属性，丢了映射可能导致属性被忽略。
不传模板时输出不含 resource map（注释里已说明边界）。

安全/边界：不做资源表（resources.arsc）解析；不支持 CDATA 之外的二进制节点（如 RES_XML_LAST）；
畸形输入抛 :class:`AxmlError`，不静默产出坏数据。
"""

from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence
from xml.sax.saxutils import escape, quoteattr

__all__ = [
    "AxmlError",
    "is_axml",
    "decode",
    "encode",
    "decode_file",
    "encode_file",
    "describe",
]

# ---- chunk 类型 -----------------------------------------------------------
RES_NULL_TYPE = 0x0000
RES_STRING_POOL_TYPE = 0x0001
RES_TABLE_TYPE = 0x0002
RES_XML_TYPE = 0x0003
RES_XML_START_NAMESPACE_TYPE = 0x0100
RES_XML_END_NAMESPACE_TYPE = 0x0101
RES_XML_START_ELEMENT_TYPE = 0x0102
RES_XML_END_ELEMENT_TYPE = 0x0103
RES_XML_CDATA_TYPE = 0x0104
RES_XML_RESOURCE_MAP_TYPE = 0x0180

# ---- typedValue 数据类型 --------------------------------------------------
TYPE_NULL = 0x00
TYPE_REFERENCE = 0x01
TYPE_ATTRIBUTE = 0x02
TYPE_STRING = 0x03
TYPE_FLOAT = 0x04
TYPE_DIMENSION = 0x05
TYPE_FRACTION = 0x06
TYPE_DYNAMIC_REFERENCE = 0x07
TYPE_DYNAMIC_ATTRIBUTE = 0x08
TYPE_INT_DEC = 0x10
TYPE_INT_HEX = 0x11
TYPE_INT_BOOLEAN = 0x12
TYPE_INT_COLOR_ARGB8 = 0x1C
TYPE_INT_COLOR_RGB8 = 0x1D
TYPE_INT_COLOR_ARGB4 = 0x1E
TYPE_INT_COLOR_RGB4 = 0x1F

#: 字符串池 flags：UTF-8 编码标记。
UTF8_FLAG = 0x100
#: 复杂的 dimension/fraction 单位（下标即 unit 值）。
_DIMENSION_UNITS = ("px", "dp", "sp", "pt", "in", "mm")
_FRACTION_UNITS = ("%", "%p")
#: 复杂值的 radix 倍数表（ResourceTypes.h: RADIX_MULTS）。
#: complex 值（dimension/fraction）的 radix 倍率。radix 越小=定点整数位越多。
#:
#: **这张表以前是反的**（写成 (2^-23, 2^-15, 2^-7, 1)），后果不是显示难看，而是
#: 所有"整数型"dimension 全解成 0：拿真实 aapt 产出的字节验证，AppCompat 的
#: 0x00001001(=16dp)/0x00004801(=72dp)/0x00003801(=56dp) 都被解成 0.0，
#: 0x03400021(=6.5dp) 解成 1664。因为编/解码共用同一张错表，round-trip 测试反而全过，
#: 只有拿真实字节对照才暴露。
#: 本文件里 `mantissa = value >> 8`（已把存储用的 <<8 除掉），所以倍率是
#: (2^0, 2^-7, 2^-15, 2^-23)。dah/apk/arsc.py 里用 `value & 0xFFFFFF00` 保留 <<8，
#: 那边对应倍率是 (2^8, 2^15, 2^23, 2^31) —— 两处等价，只是提取位置不同。
_RADIX_MULTS = (1.0, 1.0 / (1 << 7), 1.0 / (1 << 15), 1.0 / (1 << 23))
#: 与 _RADIX_MULTS 互为倒数：编码时按 radix 从小到大试，选能整除的（精度最高）
_RADIX_DIVISORS = (1 << 8, 1 << 15, 1 << 23, 1 << 31)


class AxmlError(Exception):
    """AXML 解析/编码失败（上层 ops 会转成 ``ok=False`` + ``next``）。"""


# ---------------------------------------------------------------------------
# 基础读写
# ---------------------------------------------------------------------------
def _u16(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<H", raw, offset)[0]


def _u32(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<I", raw, offset)[0]


def _i32(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<i", raw, offset)[0]


def _as_bytes(data: bytes | bytearray | str | Path) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    return Path(data).read_bytes()


def is_axml(data: bytes | bytearray | str | Path) -> bool:
    """是否是 Android 二进制 XML（首 chunk 为 RES_XML_TYPE）。"""
    try:
        raw = _as_bytes(data)
    except OSError:
        return False
    return len(raw) >= 8 and _u16(raw, 0) == RES_XML_TYPE


# ---------------------------------------------------------------------------
# 字符串池
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class _StringPool:
    """AXML 字符串池（保留原始编码方式，便于诊断）。"""

    strings: list[str] = field(default_factory=list)
    utf8: bool = False

    def get(self, index: int) -> str:
        if 0 <= index < len(self.strings):
            return self.strings[index]
        return ""


def _read_pool_string(raw: bytes, start: int, utf8: bool) -> str:
    """读单条字符串（UTF-8 / UTF-16LE 两套长度前缀，含扩展长度变体）。"""
    if utf8:
        pos = start
        first = raw[pos]
        pos += 1
        if first & 0x80:
            pos += 1  # 扩展：字符数高字节，实际只用字节长度
        second = raw[pos]
        pos += 1
        if second & 0x80:
            byte_len = ((second & 0x7F) << 8) | raw[pos]
            pos += 1
        else:
            byte_len = second
        return raw[pos:pos + byte_len].decode("utf-8", "replace")
    length = _u16(raw, start)
    pos = start + 2
    if length & 0x8000:
        length = ((length & 0x7FFF) << 16) | _u16(raw, pos)
        pos += 2
    return raw[pos:pos + length * 2].decode("utf-16-le", "replace")


def _read_string_pool(raw: bytes, pos: int, header_size: int, size: int) -> _StringPool:
    count = _u32(raw, pos + 8)
    flags = _u32(raw, pos + 16)
    strings_start = _u32(raw, pos + 20)
    utf8 = bool(flags & UTF8_FLAG)
    if pos + strings_start > pos + size:
        raise AxmlError("字符串池 stringsStart 越界")
    offsets = struct.unpack_from("<%dI" % count, raw, pos + header_size) if count else ()
    base = pos + strings_start
    pool = _StringPool(utf8=utf8)
    for offset in offsets:
        try:
            pool.strings.append(_read_pool_string(raw, base + offset, utf8))
        except (IndexError, struct.error) as exc:
            raise AxmlError(f"字符串池第 {len(pool.strings)} 条越界：{exc}") from exc
    return pool


def _utf8_len(value: int) -> bytes:
    if value > 0x7F:
        return bytes((0x80 | (value >> 8), value & 0xFF))
    return bytes((value,))


def _utf16_len(value: int) -> bytes:
    if value > 0x7FFF:
        return struct.pack("<HH", 0x8000 | (value >> 16), value & 0xFFFF)
    return struct.pack("<H", value)


def _pad4(payload: bytes) -> bytes:
    remainder = len(payload) % 4
    return payload if not remainder else payload + b"\x00" * (4 - remainder)


def _write_string_pool(strings: Sequence[str], *, utf8: bool = True) -> bytes:
    """写字符串池 chunk（每条字符串 4 字节对齐，与 aapt 一致）。"""
    encoded: list[bytes] = []
    for text in strings:
        if utf8:
            payload = text.encode("utf-8")
            item = _utf8_len(len(text)) + _utf8_len(len(payload)) + payload + b"\x00"
        else:
            payload = text.encode("utf-16-le")
            item = _utf16_len(len(text)) + payload + b"\x00\x00"
        encoded.append(_pad4(item))
    data = b"".join(encoded)
    offsets = []
    cursor = 0
    for item in encoded:
        offsets.append(cursor)
        cursor += len(item)
    header_size = 28
    strings_start = header_size + 4 * len(encoded)
    size = strings_start + len(data)
    header = struct.pack(
        "<HHIIIIII",
        RES_STRING_POOL_TYPE,
        header_size,
        size,
        len(encoded),
        0,                                # styleCount
        UTF8_FLAG if utf8 else 0,         # flags
        strings_start,
        0,                                # stylesStart
    )
    offsets_bytes = b"".join(struct.pack("<I", value) for value in offsets)
    return header + offsets_bytes + data


# ---------------------------------------------------------------------------
# 值格式化（typedValue → 可读文本）
# ---------------------------------------------------------------------------
def _complex_to_float(value: int) -> float:
    """把 dimension/fraction 的复数编码还原成浮点（带 radix）。"""
    radix = (value >> 4) & 0x3
    mantissa = value >> 8
    if mantissa & 0x800000:
        mantissa -= 1 << 24
    return mantissa * _RADIX_MULTS[radix]


def format_typed_value(data_type: int, data: int, pool: _StringPool) -> str:
    """typedValue → 可读字符串（解码端）。"""
    if data_type == TYPE_NULL:
        return ""
    if data_type == TYPE_STRING:
        return pool.get(data)
    if data_type in (TYPE_REFERENCE, TYPE_DYNAMIC_REFERENCE):
        return "@null" if data == 0 else f"@0x{data & 0xFFFFFFFF:08x}"
    if data_type in (TYPE_ATTRIBUTE, TYPE_DYNAMIC_ATTRIBUTE):
        return f"?0x{data & 0xFFFFFFFF:08x}"
    if data_type == TYPE_FLOAT:
        return _format_float(struct.unpack("<f", struct.pack("<I", data & 0xFFFFFFFF))[0])
    if data_type == TYPE_DIMENSION:
        unit = data & 0xF
        suffix = _DIMENSION_UNITS[unit] if unit < len(_DIMENSION_UNITS) else ""
        return _format_float(_complex_to_float(data & 0xFFFFFFFF)) + suffix
    if data_type == TYPE_FRACTION:
        unit = data & 0xF
        suffix = _FRACTION_UNITS[unit] if unit < len(_FRACTION_UNITS) else "%"
        return _format_float(_complex_to_float(data & 0xFFFFFFFF) * 100) + suffix
    if data_type == TYPE_INT_DEC:
        return str(_to_signed(data))
    if data_type == TYPE_INT_HEX:
        return f"0x{data & 0xFFFFFFFF:x}"
    if data_type == TYPE_INT_BOOLEAN:
        return "true" if data != 0 else "false"
    if data_type == TYPE_INT_COLOR_ARGB8:
        return f"#{data & 0xFFFFFFFF:08x}"
    if data_type == TYPE_INT_COLOR_RGB8:
        return f"#{data & 0xFFFFFF:06x}"
    if data_type == TYPE_INT_COLOR_ARGB4:
        return f"#{data & 0xFFFF:04x}"
    if data_type == TYPE_INT_COLOR_RGB4:
        return f"#{data & 0xFFF:03x}"
    return f"0x{data & 0xFFFFFFFF:x}"


def _to_signed(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value & 0x80000000 else value


def _format_float(value: float) -> str:
    """浮点紧凑显示：整数不带小数点，其余保留足够精度但不拖尾零。"""
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


# ---------------------------------------------------------------------------
# 解码
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class _Element:
    """解码过程中的元素节点。"""

    name: str
    attrs: list[tuple[str, str]] = field(default_factory=list)
    children: list["_Element | str"] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(item for item in self.children if isinstance(item, str)).strip()

    @property
    def elements(self) -> list["_Element"]:
        return [item for item in self.children if isinstance(item, _Element)]


def _iter_chunks(raw: bytes, start: int, end: int) -> Iterable[tuple[int, int, int, int]]:
    """遍历 chunk：产出 (偏移, 类型, headerSize, size)。"""
    pos = start
    while pos + 8 <= end:
        chunk_type = _u16(raw, pos)
        header_size = _u16(raw, pos + 2)
        size = _u32(raw, pos + 4)
        if size < 8 or pos + size > end:
            raise AxmlError(f"chunk 越界（偏移 {pos}, 类型 0x{chunk_type:04x}, 大小 {size}）")
        yield pos, chunk_type, header_size, size
        pos += size


def _decode_bytes(raw: bytes) -> str:
    """AXML 字节 → XML 文本。"""
    if len(raw) < 8:
        raise AxmlError("数据太短，不是 AXML")
    xml_type = _u16(raw, 0)
    if xml_type != RES_XML_TYPE:
        raise AxmlError(f"不是 AXML（首 chunk 类型 0x{xml_type:04x}，应为 0x0003）")
    total = _u32(raw, 4)
    end = min(len(raw), total) if total else len(raw)

    pool: _StringPool | None = None
    resource_map: list[int] = []
    prefixes: dict[str, str] = {}       # uri → prefix
    ns_stack: list[str] = []
    root: _Element | None = None
    stack: list[_Element] = []
    pending_ns: list[tuple[str, str]] = []   # 在下一个元素上输出的 xmlns

    for pos, chunk_type, header_size, size in _iter_chunks(raw, 8, end):
        if chunk_type == RES_STRING_POOL_TYPE:
            pool = _read_string_pool(raw, pos, header_size, size)
            continue
        if chunk_type == RES_XML_RESOURCE_MAP_TYPE:
            count = (size - header_size) // 4
            resource_map = list(struct.unpack_from("<%dI" % count, raw, pos + header_size))
            continue
        if pool is None:
            raise AxmlError("AXML 结构错误：字符串池不在最前面")

        if chunk_type in (RES_XML_START_NAMESPACE_TYPE, RES_XML_END_NAMESPACE_TYPE):
            prefix_index = _u32(raw, pos + header_size)
            uri_index = _u32(raw, pos + header_size + 4)
            prefix = pool.get(prefix_index)
            uri = pool.get(uri_index)
            if chunk_type == RES_XML_START_NAMESPACE_TYPE:
                prefixes[uri] = prefix
                ns_stack.append(uri)
                pending_ns.append((prefix, uri))
            elif ns_stack:
                ns_stack.pop()
            continue
        if chunk_type == RES_XML_START_ELEMENT_TYPE:
            ns_index = _i32(raw, pos + header_size)
            name_index = _u32(raw, pos + header_size + 4)
            attribute_start = _u16(raw, pos + header_size + 8)
            attribute_size = _u16(raw, pos + header_size + 10)
            attribute_count = _u16(raw, pos + header_size + 12)
            name = pool.get(name_index) or f"element_{name_index}"
            uri = pool.get(ns_index) if ns_index >= 0 else ""
            prefix = prefixes.get(uri, "") if uri else ""
            tag = f"{prefix}:{name}" if prefix else name
            element = _Element(name=tag)
            for xml_prefix, xml_uri in pending_ns:
                element.attrs.append((f"xmlns:{xml_prefix}" if xml_prefix else "xmlns", xml_uri))
            pending_ns.clear()
            attr_base = pos + header_size + attribute_start
            if attribute_size < 20:
                raise AxmlError(f"属性大小异常：{attribute_size}")
            for index in range(attribute_count):
                item = attr_base + index * attribute_size
                attr_ns = _i32(raw, item)
                attr_name_index = _u32(raw, item + 4)
                attr_raw_index = _i32(raw, item + 8)
                data_type = raw[item + 15]
                data = _u32(raw, item + 16)
                attr_name = pool.get(attr_name_index)
                if not attr_name:
                    # 池里没有名字 → 用资源映射里的 id 诚实显示，绝不臆造名字
                    if attr_name_index < len(resource_map):
                        attr_name = f"attr_0x{resource_map[attr_name_index]:08x}"
                    else:
                        attr_name = f"attr_0x{attr_name_index:08x}"
                attr_uri = pool.get(attr_ns) if attr_ns >= 0 else ""
                attr_prefix = prefixes.get(attr_uri, "") if attr_uri else ""
                qualified = f"{attr_prefix}:{attr_name}" if attr_prefix else attr_name
                value = _attr_text(pool, attr_raw_index, data_type, data)
                element.attrs.append((qualified, value))
            if stack:
                stack[-1].children.append(element)
            elif root is None:
                root = element
            else:
                raise AxmlError("AXML 出现多个根元素")
            stack.append(element)
            continue
        if chunk_type == RES_XML_END_ELEMENT_TYPE:
            if stack:
                stack.pop()
            continue
        if chunk_type == RES_XML_CDATA_TYPE:
            data_index = _u32(raw, pos + header_size)
            text = pool.get(data_index)
            if text and stack:
                stack[-1].children.append(text)
            continue
        # 其它 chunk（少见）不影响语义，跳过

    if root is None:
        raise AxmlError("AXML 里没有根元素")
    lines: list[str] = []
    _render(root, lines, 0)
    return "\n".join(lines)


def _attr_text(pool: _StringPool, raw_index: int, data_type: int, data: int) -> str:
    """属性值优先用 typedValue（保留类型语义），为空再退回原始字符串。"""
    if data_type == TYPE_STRING:
        return pool.get(data)
    text = format_typed_value(data_type, data, pool)
    if not text and 0 <= raw_index < len(pool.strings):
        return pool.strings[raw_index]
    return text


def _render(element: _Element, lines: list[str], depth: int) -> None:
    pad = "  " * depth
    attrs = "".join(f" {key}={quoteattr(value)}" for key, value in element.attrs)
    children = element.elements
    text = element.text
    if not children and not text:
        lines.append(f"{pad}<{element.name}{attrs}/>")
        return
    if not children:
        lines.append(f"{pad}<{element.name}{attrs}>{escape(text)}</{element.name}>")
        return
    lines.append(f"{pad}<{element.name}{attrs}>")
    for child in element.children:
        if isinstance(child, _Element):
            _render(child, lines, depth + 1)
        else:
            stripped = child.strip()
            if stripped:
                lines.append("  " * (depth + 1) + escape(stripped))
    lines.append(f"{pad}</{element.name}>")


def decode(data: bytes | bytearray | str | Path) -> str:
    """AXML（bytes 或文件路径）→ 可读 XML 文本。"""
    return _decode_bytes(_as_bytes(data))


def decode_file(path: str | Path) -> str:
    """读文件并解码成 XML 文本。"""
    return _decode_bytes(Path(path).read_bytes())


def describe(data: bytes | bytearray | str | Path) -> dict[str, Any]:
    """只读头部，给出 AXML 概况（不解全量），用于诊断。"""
    raw = _as_bytes(data)
    if not is_axml(raw):
        return {"ok": False, "reason": "不是 AXML", "bytes": len(raw)}
    pool_size = 0
    strings = 0
    utf8 = False
    elements = 0
    for pos, chunk_type, header_size, size in _iter_chunks(raw, 8, min(len(raw), _u32(raw, 4) or len(raw))):
        if chunk_type == RES_STRING_POOL_TYPE:
            strings = _u32(raw, pos + 8)
            utf8 = bool(_u32(raw, pos + 16) & UTF8_FLAG)
            pool_size = size
        elif chunk_type == RES_XML_START_ELEMENT_TYPE:
            elements += 1
    return {
        "ok": True,
        "bytes": len(raw),
        "header_size": _u16(raw, 2),
        "total_size": _u32(raw, 4),
        "strings": strings,
        "pool_bytes": pool_size,
        "utf8": utf8,
        "elements": elements,
    }


# ---------------------------------------------------------------------------
# 编码
# ---------------------------------------------------------------------------
#: 从模板里学到的属性名 → 资源 id（Android 按 id 匹配属性，丢了会出问题）。
_TEMPLATE_RES_IDS: dict[str, int] = {}


def _template_resource_map(template: bytes) -> dict[str, int]:
    """从模板 AXML 里抽出「属性名字符串 → 资源 id」。"""
    raw = _as_bytes(template)
    if not is_axml(raw):
        return {}
    total = _u32(raw, 4) or len(raw)
    pool: _StringPool | None = None
    resource_map: list[int] = []
    for pos, chunk_type, header_size, size in _iter_chunks(raw, 8, min(len(raw), total)):
        if chunk_type == RES_STRING_POOL_TYPE and pool is None:
            pool = _read_string_pool(raw, pos, header_size, size)
        elif chunk_type == RES_XML_RESOURCE_MAP_TYPE:
            count = (size - header_size) // 4
            resource_map = list(struct.unpack_from("<%dI" % count, raw, pos + header_size))
    if pool is None:
        return {}
    mapping: dict[str, int] = {}
    for index, res_id in enumerate(resource_map):
        name = pool.get(index)
        if name and res_id:
            mapping.setdefault(name, res_id)
    return mapping


_XMLNS_RE = None


def _extract_namespaces(text: str) -> dict[str, str]:
    """从 XML 文本里抽 xmlns 声明（ElementTree 解析后不带这些声明）。"""
    import re

    global _XMLNS_RE
    if _XMLNS_RE is None:
        _XMLNS_RE = re.compile(r'xmlns(?::([A-Za-z_][\w.\-]*))?\s*=\s*"([^"]*)"')
    found: dict[str, str] = {}
    for match in _XMLNS_RE.finditer(text):
        found[match.group(1) or ""] = match.group(2)
    return found


def _split_tag(tag: str, ns_map: dict[str, str]) -> tuple[str, str]:
    """``{uri}name`` → (uri, name)；普通名字 → ("", name)。"""
    if tag.startswith("{"):
        close = tag.find("}")
        if close > 0:
            return tag[1:close], tag[close + 1:]
    return "", tag


def _typed_from_text(value: str, pool_index: int) -> tuple[int, int, int]:
    """文本 → (dataType, data, rawValueIndex)；无法推断类型时按字符串存池。"""
    text = value.strip()
    if text.startswith("@0x") or text.startswith("@0X"):
        try:
            return TYPE_REFERENCE, int(text[3:], 16) & 0xFFFFFFFF, pool_index
        except ValueError:
            pass
    if text in ("@null", "@empty"):
        return TYPE_REFERENCE, 0, pool_index
    if text.startswith("?0x") or text.startswith("?0X"):
        try:
            return TYPE_ATTRIBUTE, int(text[2:], 16) & 0xFFFFFFFF, pool_index
        except ValueError:
            pass
    lowered = text.lower()
    if lowered == "true":
        return TYPE_INT_BOOLEAN, 0xFFFFFFFF, pool_index
    if lowered == "false":
        return TYPE_INT_BOOLEAN, 0, pool_index
    if text.startswith("#") and 3 < len(text) <= 9:
        digits = text[1:]
        try:
            number = int(digits, 16)
        except ValueError:
            return TYPE_STRING, pool_index, pool_index
        if len(digits) == 8:
            return TYPE_INT_COLOR_ARGB8, number, pool_index
        if len(digits) == 6:
            return TYPE_INT_COLOR_RGB8, number, pool_index
        if len(digits) == 4:
            return TYPE_INT_COLOR_ARGB4, number, pool_index
        if len(digits) == 3:
            return TYPE_INT_COLOR_RGB4, number, pool_index
        return TYPE_STRING, pool_index, pool_index
    for unit_index, unit in enumerate(_DIMENSION_UNITS):
        if text.endswith(unit) and len(text) > len(unit):
            try:
                amount = float(text[:-len(unit)])
            except ValueError:
                break
            return TYPE_DIMENSION, _encode_complex(amount, unit_index), pool_index
    for unit_index, unit in enumerate(_FRACTION_UNITS):
        if text.endswith(unit) and len(text) > len(unit):
            try:
                amount = float(text[:-len(unit)]) / 100.0
            except ValueError:
                break
            return TYPE_FRACTION, _encode_complex(amount, unit_index), pool_index
    if text.startswith(("0x", "0X")):
        try:
            return TYPE_INT_HEX, int(text, 16) & 0xFFFFFFFF, pool_index
        except ValueError:
            pass
    if _is_int(text):
        return TYPE_INT_DEC, int(text) & 0xFFFFFFFF, pool_index
    if _is_float(text):
        return TYPE_FLOAT, struct.unpack("<I", struct.pack("<f", float(text)))[0], pool_index
    return TYPE_STRING, pool_index, pool_index


def _is_int(text: str) -> bool:
    body = text[1:] if text.startswith(("+", "-")) else text
    return bool(body) and body.isdigit()


def _is_float(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return ("." in text or "e" in text.lower()) and not text.lower() in ("inf", "-inf", "nan")


def _encode_complex(amount: float, unit: int) -> int:
    """浮点 + 单位 → dimension/fraction 的复数编码（`_complex_to_float` 的逆）。

    mantissa 在 data 里占 bit8-31（暗含 <<8），所以按 radix 0→3 依次试：
    倍率越大越精确，但可表示范围越小；挑第一个能整除（低 8 位为 0）且不越界的。
    """
    for radix, divisor in enumerate(_RADIX_DIVISORS):
        mantissa = int(round(amount * divisor))
        if not (-(1 << 31) < mantissa < (1 << 31)):
            continue
        if mantissa & 0xFF:  # 低 8 位存不进 data
            continue
        return ((mantissa & 0xFFFFFF00) | (radix << 4) | (unit & 0xF)) & 0xFFFFFFFF
    mantissa = int(round(amount)) << 8
    return ((mantissa & 0xFFFFFF00) | (3 << 4) | (unit & 0xF)) & 0xFFFFFFFF


def encode(
    xml_text: str,
    *,
    template: bytes | bytearray | str | Path | None = None,
    utf8: bool = True,
) -> bytes:
    """XML 文本 → AXML 字节。

    ``template``：原始 AXML 字节（或路径）。传了就从里面复用「属性名 → 资源 id」映射，
    这样重新编码的 AndroidManifest 仍能被 Android 按 id 正确识别属性（强烈建议传）。
    """
    text = str(xml_text or "").strip()
    if not text:
        raise AxmlError("XML 文本为空")
    ns_map = _extract_namespaces(text)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise AxmlError(f"XML 语法错误：{exc}") from exc

    res_ids = _template_resource_map(_as_bytes(template)) if template is not None else {}

    # ---- 收集字符串池（属性名能命中模板资源 id 的排前面，resource map 据此生成）----
    attr_names: list[str] = []
    other_strings: list[str] = []
    seen: set[str] = set()

    def remember(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            other_strings.append(name)

    def walk(node: ET.Element) -> None:
        uri, local = _split_tag(node.tag, ns_map)
        remember(local)
        for key, value in node.attrib.items():
            attr_uri, attr_name = _split_tag(key, ns_map)
            if attr_name in res_ids:
                if attr_name not in attr_names:
                    attr_names.append(attr_name)
            else:
                remember(attr_name)
            remember(value)
        if node.text and node.text.strip():
            remember(node.text.strip())
        for child in node:
            walk(child)

    walk(root)
    for uri in ns_map.values():
        remember(uri)
    for prefix in ns_map:
        if prefix:
            remember(prefix)

    pool_strings = list(attr_names) + [item for item in other_strings if item not in attr_names]
    index_of = {value: index for index, value in enumerate(pool_strings)}
    resource_map = [res_ids[name] for name in attr_names]

    def idx(value: str) -> int:
        return index_of.get(value, -1)

    # ---- 组装 chunk ----
    chunks: list[bytes] = []
    pool_chunk = _write_string_pool(pool_strings, utf8=utf8)
    chunks.append(pool_chunk)
    if resource_map:
        chunks.append(struct.pack("<HHI", RES_XML_RESOURCE_MAP_TYPE, 8, 8 + 4 * len(resource_map))
                      + b"".join(struct.pack("<I", item) for item in resource_map))

    # 命名空间声明：统一在最外层元素前发一次（比 aapt 更宽松，但语义等价）
    namespace_chunks: list[bytes] = []
    for prefix, uri in ns_map.items():
        prefix_index = idx(prefix) if prefix else -1
        uri_index = idx(uri)
        node = struct.pack(
            "<HHIIIiI", RES_XML_START_NAMESPACE_TYPE, 16, 24, 1, 0xFFFFFFFF, prefix_index, uri_index,
        )
        namespace_chunks.append(node)
    chunks.extend(namespace_chunks)

    # 只编码根元素；子树由 _encode_subtree 递归处理（否则子元素会被编码两次）
    _encode_subtree(root, ns_map, idx, chunks)

    for prefix, uri in reversed(list(ns_map.items())):
        prefix_index = idx(prefix) if prefix else -1
        uri_index = idx(uri)
        chunks.append(struct.pack(
            "<HHIIIiI", RES_XML_END_NAMESPACE_TYPE, 16, 24, 1, 0xFFFFFFFF, prefix_index, uri_index,
        ))

    payload = b"".join(chunks)
    return struct.pack("<HHI", RES_XML_TYPE, 8, 8 + len(payload)) + payload


def _encode_subtree(node: ET.Element, ns_map: dict[str, str], idx: Any, chunks: list[bytes]) -> None:
    """递归编码非根元素（根元素的命名空间/资源映射由外层统一处理）。"""
    uri, local = _split_tag(node.tag, ns_map)
    name_index = idx(local)
    ns_index = idx(uri) if uri else -1
    attributes: list[bytes] = []
    for key, value in node.attrib.items():
        attr_uri, attr_name = _split_tag(key, ns_map)
        attr_ns = idx(attr_uri) if attr_uri else -1
        attr_name_index = idx(attr_name)
        raw_index = idx(value)
        data_type, data, _ = _typed_from_text(value, raw_index)
        attributes.append(struct.pack(
            "<iIiHBBI", attr_ns, attr_name_index, raw_index, 8, 0, data_type, data & 0xFFFFFFFF,
        ))
    chunks.append(struct.pack(
        "<HHIIIiIHHHHHH",
        RES_XML_START_ELEMENT_TYPE,
        16,
        36 + 20 * len(attributes),
        1,
        0xFFFFFFFF,
        ns_index,
        name_index,
        20,
        20,
        len(attributes),
        0,
        0,
        0,
    ) + b"".join(attributes))
    if node.text and node.text.strip():
        text_value = node.text.strip()
        text_index = idx(text_value)
        chunks.append(struct.pack(
            "<HHIIIiHBBI",
            RES_XML_CDATA_TYPE,
            16,
            28,
            1,
            0xFFFFFFFF,
            text_index,
            8,
            0,
            TYPE_STRING,
            text_index,
        ))
    for child in node:
        _encode_subtree(child, ns_map, idx, chunks)
    chunks.append(struct.pack(
        "<HHIIIiI", RES_XML_END_ELEMENT_TYPE, 16, 24, 1, 0xFFFFFFFF, ns_index, name_index,
    ))


def encode_file(
    xml_path: str | Path,
    out_path: str | Path | None = None,
    *,
    template: bytes | bytearray | str | Path | None = None,
) -> dict[str, Any]:
    """把 XML 文本文件编码成 AXML；``out_path`` 为空时返回字节（不落盘）。"""
    text = Path(xml_path).read_text(encoding="utf-8")
    payload = encode(text, template=template)
    if out_path is None:
        return {"ok": True, "bytes": len(payload), "data": payload}
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return {"ok": True, "bytes": len(payload), "path": str(target)}
