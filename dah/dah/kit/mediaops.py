"""dah/kit/mediaops.py — 媒体家族：图片信息/EXIF/调色板/指纹、转码缩放裁剪、纯 stdlib SVG 图表。

契约（docs/KIT_CONTRACT.md §5.7）：
    subs: info(默认) exif convert resize crop palette chart hash

边界：
- PNG / JPEG / GIF / BMP 的 **info/exif/palette/hash 全部纯 stdlib**（PNG 8bit RGB/RGBA/灰度/调色板、
  JPEG 取 SOFn 尺寸 + APP1 EXIF/TIFF、GIF 逻辑屏幕/帧数/全局色表、BMP 文件头+DIB）：
  解析不了的变体（16bit、Adam7 隔行、12bit、CMYK、progressive 像素统计等）**诚实 R.fail**「该变体不支持」；
- convert/resize/crop：有 PIL 走 PIL（质量最好）；没 PIL 时 PNG↔BMP 同色型可无损转换，
  其它组合诚实 R.fail 并提示「需 PIL：pip install pillow」；
- chart 不依赖 matplotlib：纯 stdlib 生成 SVG（bar/line/pie/scatter，含坐标轴/刻度/图例/标题），
  输出必须走 safety.resolve_write（默认写到 params.out，根内）。
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
import zlib
from pathlib import Path
from typing import Any, Iterable

from .. import paths
from . import optdep
from . import nlintake
from . import result as R
from . import safety
from .spec import Spec, Sub

#: 图片文件读取上限（8MB，与 safety 口径一致；大图请先转码/裁剪）
MAX_IMAGE_BYTES = 8 << 20
#: 调色板返回的最大主色数
MAX_PALETTE = 12
#: SVG 画布默认尺寸
DEFAULT_CHART_WIDTH = 640
DEFAULT_CHART_HEIGHT = 400
#: SVG 图表配色（确定性、不随机）
CHART_COLORS: tuple[str, ...] = (
    "#2563EB", "#EA580C", "#16A34A", "#9333EA", "#DC2626",
    "#0891B2", "#CA8A04", "#4F46E5", "#DB2777", "#65A30D",
)

SPEC = Spec(
    name="media",
    subs=(
        Sub("info", "图片基本信息（格式/尺寸/位深/透明/帧数）", "path"),
        Sub("exif", "读 EXIF/元数据（JPEG APP1、PNG eXIf/tEXt）", "path"),
        Sub("convert", "图片转码（PIL 优先；无 PIL 时 PNG↔BMP 无损）", "path, out, format?"),
        Sub("resize", "等比/指定尺寸缩放（需 PIL）", "path, out, width?, height?, scale?"),
        Sub("crop", "裁剪 region/box（需 PIL）", "path, out, box?, x?, y?, w?, h?"),
        Sub("palette", "主色/调色板（PNG/GIF/BMP 纯 stdlib；JPEG 需 PIL）", "path, limit?"),
        Sub("chart", "生成 SVG 图表（bar/line/pie/scatter）", "kind, data, out?, title?, labels?"),
        Sub("hash", "文件指纹（sha256/md5/sha1）", "path, algo?"),
    ),
    when="图片信息/EXIF/调色板/指纹；转码缩放裁剪；纯 stdlib SVG 图表",
    args="path, out?, width?, height?, box?, region?, kind?, data?, labels?, title?, algo?",
    # 示例必须指向**真实存在且是图片**的文件：原来写 a.png（不存在）会报"文件不存在"；
    # 改成 docs/BENCH.md 也不行——`media info` 会校验图片魔数，非图片直接拒绝
    # （"无法识别图片格式"）。data/demo/ui_demo.png 是仓库里自带的样例图片。
    example='{"action":"media","params":{"sub":"info","path":"data/demo/ui_demo.png"}}',
    keywords={
        "缩小": 3,
        "放大": 3,
        "缩放": 3,
        "改尺寸": 3,
        "缩到": 3,
        "这张图": 2,
        "那张图": 2,
        "图片转": 3,
        "图片压缩": 3,
        "图片信息": 3,
        "图片尺寸": 3,
        "图片格式": 3,
        "转换图片": 3,
        "压缩图片": 3,
        "缩略图": 3,
        "裁剪图片": 3,
        "旋转图片": 3,
        "exif": 3,
        "主色": 3,
        "取色": 3,
        "柱状图": 3,
        "折线图": 3,
        "饼图": 3,
        "散点图": 3,
        "生成图表": 3,
        "图片指纹": 3,
    },
    module=__name__,
    cost="medium",
    safety=("media:decode", "fs:write"),
)


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """媒体家族统一入口：sub → handler；任何异常都降级成可读失败。"""
    handler = _SUB.get(sub)
    if handler is None:  # Registry 已拦，双保险
        return R.fail(f"media 不支持 {sub}", next_="dah_help query=media 看子命令")
    try:
        return handler(task, params or {}, budget)
    except _MediaError as exc:
        return R.fail(str(exc), next_=exc.next_hint or "检查文件/参数；必要时先 sub=info", data=exc.data)
    except Exception as exc:  # noqa: BLE001 - 家族 handler 不允许把异常抛给注册表
        return R.fail(
            f"media({sub}) 处理失败：{type(exc).__name__}: {exc}",
            next_="换参数重试；持续失败用 sub=info 确认文件格式，或 action=diagnose",
            data={"family": "media", "sub": sub},
        )


class _MediaError(RuntimeError):
    """可预期的业务失败（转成 R.fail，不打印 traceback）。"""

    def __init__(self, message: str, *, next_hint: str = "", data: Any = None) -> None:
        super().__init__(message)
        self.next_hint = next_hint
        self.data = data if data is not None else {}


# ---------------------------------------------------------------------------
# 通用 IO / 格式嗅探
# ---------------------------------------------------------------------------
def _read_target(params: dict[str, Any], task: str) -> tuple[Path | None, str]:
    raw = nlintake.path_or_task(
        {**params, "image": params.get("image") or ""}, task, "path", "file", "image"
    )
    return safety.resolve_read(raw, params)


def _read_bytes(params: dict[str, Any], task: str) -> tuple[Path | None, bytes, str]:
    path, why = _read_target(params, task)
    if path is None:
        return None, b"", why
    try:
        data = path.read_bytes()
    except OSError as exc:
        return None, b"", f"读取失败：{exc}"
    if len(data) > MAX_IMAGE_BYTES:
        return None, b"", f"文件过大（{len(data) / (1 << 20):.1f} MB > 8 MB），先转码/裁剪"
    return path, data, ""


def sniff_format(data: bytes) -> str:
    """按魔数识别图片格式（返回 png/jpeg/gif/bmp/unknown）。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:2] == b"BM":
        return "bmp"
    return "unknown"


def _fmt_name(fmt: str) -> str:
    return {"png": "PNG", "jpeg": "JPEG", "gif": "GIF", "bmp": "BMP"}.get(fmt, fmt.upper())


# ---------------------------------------------------------------------------
# PNG：chunks + 8bit 像素解码（5 种行过滤器）
# ---------------------------------------------------------------------------
def _png_chunks(data: bytes) -> dict[str, Any]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise _MediaError("不是合法 PNG（魔数不匹配）")
    pos = 8
    chunks: list[tuple[str, bytes]] = []
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        if pos + length + 4 > len(data):
            raise _MediaError("PNG 数据被截断（chunk 长度超出文件）")
        body = data[pos : pos + length]
        crc = struct.unpack(">I", data[pos + length : pos + length + 4])[0]
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != crc:
            raise _MediaError(f"PNG chunk {ctype.decode('latin-1')} CRC 校验失败（文件损坏）")
        pos += length + 4
        chunks.append((ctype.decode("latin-1"), body))
        if ctype == b"IEND":
            break
    out: dict[str, Any] = {"chunks": chunks, "plte": None, "trns": None, "idat": b"", "exif": b"", "text": {}}
    for ctype, body in chunks:
        if ctype == "IHDR":
            if len(body) != 13:
                raise _MediaError("PNG IHDR 长度非法")
            width, height, depth, color, compression, filter_method, interlace = struct.unpack(">IIBBBBB", body)
            out.update(
                {
                    "width": width,
                    "height": height,
                    "bit_depth": depth,
                    "color_type": color,
                    "compression": compression,
                    "filter": filter_method,
                    "interlace": interlace,
                }
            )
        elif ctype == "PLTE":
            out["plte"] = body
        elif ctype == "tRNS":
            out["trns"] = body
        elif ctype == "IDAT":
            out["idat"] += body
        elif ctype == "eXIf":
            out["exif"] = body
        elif ctype == "tEXt":
            key, _, value = body.partition(b"\x00")
            out["text"][key.decode("latin-1", "replace")] = value.decode("latin-1", "replace")
        elif ctype == "iTXt":
            # iTXt 是 **UTF-8** 文本块（中文元数据都用它）：keyword\0compflag\0compmethod\0lang\0translated\0text
            parts = body.split(b"\x00", 5)
            if len(parts) == 6:
                keyword, _flag, _method, _lang, _trans, value = parts
                out["text"][keyword.decode("latin-1", "replace")] = value.decode("utf-8", "replace")
        elif ctype == "zTXt":
            # zTXt：keyword\0method\0<zlib 压缩的 latin-1 文本>
            keyword, _, rest = body.partition(b"\x00")
            if rest[:1] == b"\x00":
                try:
                    value = zlib.decompress(rest[1:]).decode("latin-1", "replace")
                except zlib.error:
                    value = ""
                if value:
                    out["text"][keyword.decode("latin-1", "replace")] = value
        elif ctype == "pHYs" and len(body) == 9:
            xppm, yppm, unit = struct.unpack(">IIB", body)
            out["dpi"] = (round(xppm * 0.0254), round(yppm * 0.0254)) if unit == 1 else None
    if "width" not in out:
        raise _MediaError("PNG 缺少 IHDR")
    return out


_COLOR_NAMES = {0: "灰度", 2: "RGB", 3: "调色板", 4: "灰度+Alpha", 6: "RGBA"}


def _png_header_text(info: dict[str, Any]) -> str:
    color = int(info.get("color_type") or 0)
    return (
        f"{_fmt_name('png')} {info['width']}x{info['height']} "
        f"{info.get('bit_depth')}bit {_COLOR_NAMES.get(color, f'类型{color}')}"
    )


def _png_pixels(data: bytes, info: dict[str, Any]) -> tuple[int, int, int, list[tuple[int, ...]]]:
    """解码 8bit 非隔行 PNG 像素：返回 (w,h,channels,pixels)。不支持变体抛 _MediaError。"""
    width = int(info["width"])
    height = int(info["height"])
    depth = int(info["bit_depth"])
    color = int(info["color_type"])
    interlace = int(info["interlace"])
    if depth != 8:
        raise _MediaError(f"该变体不支持：PNG {depth}bit（纯 stdlib 只解 8bit）", next_hint="转成 8bit 后重试，或装 PIL")
    if interlace != 0:
        raise _MediaError("该变体不支持：PNG Adam7 隔行（纯 stdlib 只解非隔行）", next_hint="去掉隔行后重试，或装 PIL")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if channels is None:
        raise _MediaError(f"该变体不支持：PNG color_type={color}")
    raw = zlib.decompress(info["idat"])
    stride = width * channels
    expected = (stride + 1) * height
    if len(raw) < expected:
        raise _MediaError("PNG IDAT 数据不足（文件损坏或被截断）")
    rows: list[bytearray] = []
    pos = 0
    previous = bytearray(stride)
    for _ in range(height):
        filter_type = raw[pos]
        pos += 1
        row = bytearray(raw[pos : pos + stride])
        pos += stride
        _unfilter_row(filter_type, row, previous, channels)
        rows.append(row)
        previous = row
    plte = info.get("plte") or b""
    trns = info.get("trns") or b""
    pixels: list[tuple[int, ...]] = []
    if color == 3:
        if not plte:
            raise _MediaError("PNG 调色板图缺 PLTE")
        palette = [(plte[i], plte[i + 1], plte[i + 2], trns[i // 3] if i // 3 < len(trns) else 255) for i in range(0, len(plte), 3)]
        for row in rows:
            for index in row:
                if index >= len(palette):
                    raise _MediaError("PNG 调色板索引越界（文件损坏）")
                pixels.append(palette[index])
        return width, height, 4, pixels
    if color == 0:
        for row in rows:
            for value in row:
                pixels.append((value, value, value, 255))
        return width, height, 4, pixels
    if color == 4:
        for row in rows:
            for index in range(0, len(row), 2):
                gray = row[index]
                pixels.append((gray, gray, gray, row[index + 1]))
        return width, height, 4, pixels
    if color == 2:
        for row in rows:
            for index in range(0, len(row), 3):
                pixels.append((row[index], row[index + 1], row[index + 2], 255))
        return width, height, 4, pixels
    for row in rows:  # RGBA
        for index in range(0, len(row), 4):
            pixels.append((row[index], row[index + 1], row[index + 2], row[index + 3]))
    return width, height, 4, pixels


def _unfilter_row(filter_type: int, row: bytearray, previous: bytearray, channels: int) -> None:
    """5 种 PNG 行过滤器逆运算（原地修改 row）。"""
    length = len(row)
    if filter_type == 0:
        return
    if filter_type == 1:  # Sub
        for index in range(channels, length):
            row[index] = (row[index] + row[index - channels]) & 0xFF
        return
    if filter_type == 2:  # Up
        for index in range(length):
            row[index] = (row[index] + previous[index]) & 0xFF
        return
    if filter_type == 3:  # Average
        for index in range(length):
            left = row[index - channels] if index >= channels else 0
            row[index] = (row[index] + ((left + previous[index]) >> 1)) & 0xFF
        return
    if filter_type == 4:  # Paeth
        for index in range(length):
            left = row[index - channels] if index >= channels else 0
            up = previous[index]
            up_left = previous[index - channels] if index >= channels else 0
            row[index] = (row[index] + _paeth(left, up, up_left)) & 0xFF
        return
    raise _MediaError(f"PNG 行过滤器类型非法：{filter_type}")


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


# ---------------------------------------------------------------------------
# GIF：逻辑屏幕 / 帧数 / 全局色表 / 首帧 LZW 像素
# ---------------------------------------------------------------------------
def _gif_parse(data: bytes) -> dict[str, Any]:
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise _MediaError("不是合法 GIF（版本头不匹配）")
    if len(data) < 13:
        raise _MediaError("GIF 数据被截断（缺逻辑屏幕描述符）")
    width, height, packed, bg_index, _aspect = struct.unpack("<HHBBB", data[6:13])
    has_gct = bool(packed & 0x80)
    gct_size = 2 ** ((packed & 0x07) + 1) if has_gct else 0
    pos = 13
    gct: list[tuple[int, int, int]] = []
    if has_gct:
        for index in range(gct_size):
            chunk = data[pos + index * 3 : pos + index * 3 + 3]
            if len(chunk) < 3:
                raise _MediaError("GIF 全局色表被截断")
            gct.append((chunk[0], chunk[1], chunk[2]))
        pos += gct_size * 3
    frames = 0
    transparent = False
    first_frame_pixels: list[tuple[int, int, int, int]] | None = None
    while pos < len(data):
        block = data[pos]
        pos += 1
        if block == 0x3B:  # trailer
            break
        if block == 0x21:  # extension
            if pos >= len(data):
                break
            label = data[pos]
            pos += 1
            if label == 0xF9 and pos + 6 <= len(data):  # graphics control
                gce_packed = data[pos]
                transparent = transparent or bool(gce_packed & 0x01)
            pos = _skip_gif_subblocks(data, pos)
            continue
        if block == 0x2C:  # image descriptor
            if pos + 9 > len(data):
                raise _MediaError("GIF 图像描述符被截断")
            left, top, fw, fh, ipacked = struct.unpack("<HHHHB", data[pos : pos + 9])
            pos += 9
            local_ct = bool(ipacked & 0x80)
            if local_ct:
                pos += 2 ** ((ipacked & 0x07) + 1) * 3
            if pos >= len(data):
                raise _MediaError("GIF 缺图像数据")
            lzw_min = data[pos]
            pos += 1
            sub_blocks: list[bytes] = []
            while pos < len(data):
                size = data[pos]
                pos += 1
                if size == 0:
                    break
                sub_blocks.append(data[pos : pos + size])
                pos += size
            frames += 1
            if first_frame_pixels is None and gct:
                try:
                    indexes = _lzw_decode(lzw_min, b"".join(sub_blocks), fw * fh)
                    first_frame_pixels = [
                        (gct[index][0], gct[index][1], gct[index][2], 0 if transparent else 255)
                        for index in indexes
                        if index < len(gct)
                    ]
                except _MediaError:
                    first_frame_pixels = []
            continue
        # 未知块：尝试按子块跳过，失败则停止
        pos -= 1
        break
    return {
        "width": width,
        "height": height,
        "frames": max(1, frames),
        "global_palette": gct,
        "transparent": transparent,
        "pixels": first_frame_pixels or [],
    }


def _skip_gif_subblocks(data: bytes, pos: int) -> int:
    while pos < len(data):
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size
    return pos


def _lzw_decode(min_code_size: int, payload: bytes, expected: int) -> list[int]:
    """GIF LZW 解码（纯 stdlib，供调色板统计用）。"""
    if min_code_size < 2 or min_code_size > 11:
        raise _MediaError("GIF LZW min_code_size 非法")
    clear_code = 1 << min_code_size
    end_code = clear_code + 1
    code_size = min_code_size + 1
    dictionary: dict[int, list[int]] = {index: [index] for index in range(clear_code)}
    next_code = end_code + 1
    bit_buffer = 0
    bit_count = 0
    out: list[int] = []
    previous: list[int] | None = None
    for byte in payload:
        bit_buffer |= byte << bit_count
        bit_count += 8
        while bit_count >= code_size:
            code = bit_buffer & ((1 << code_size) - 1)
            bit_buffer >>= code_size
            bit_count -= code_size
            if code == clear_code:
                dictionary = {index: [index] for index in range(clear_code)}
                code_size = min_code_size + 1
                next_code = end_code + 1
                previous = None
                continue
            if code == end_code:
                return out[:expected] if expected else out
            if code in dictionary:
                entry = dictionary[code]
            elif code == next_code and previous is not None:
                entry = previous + [previous[0]]
            else:
                raise _MediaError("GIF LZW 数据损坏（未知编码）")
            out.extend(entry)
            if previous is not None and next_code < 4096:
                dictionary[next_code] = previous + [entry[0]]
                next_code += 1
                if next_code == (1 << code_size) and code_size < 12:
                    code_size += 1
            previous = entry
            if expected and len(out) >= expected:
                return out[:expected]
    return out[:expected] if expected else out


# ---------------------------------------------------------------------------
# BMP：文件头 / DIB / 8·24·32bpp 像素解码
# ---------------------------------------------------------------------------
def _bmp_parse(data: bytes) -> dict[str, Any]:
    if data[:2] != b"BM":
        raise _MediaError("不是合法 BMP（缺 BM 魔数）")
    if len(data) < 54:
        raise _MediaError("BMP 数据被截断（小于 54 字节）")
    file_size, _reserved1, _reserved2, pixel_offset = struct.unpack("<IHHI", data[2:14])
    dib_size = struct.unpack("<I", data[14:18])[0]
    if dib_size < 40:
        raise _MediaError(f"该变体不支持：BMP DIB 头 {dib_size} 字节（只支持 BITMAPINFOHEADER 40+）")
    width, height, planes, bpp, compression = struct.unpack("<iiHHI", data[18:34])
    if width <= 0 or height == 0:
        raise _MediaError("BMP 尺寸非法（width<=0 或 height=0）")
    top_down = height < 0
    height = abs(height)
    if compression not in (0, 3):
        raise _MediaError(f"该变体不支持：BMP 压缩方式 {compression}（只支持 BI_RGB/BI_BITFIELDS）")
    palette: list[tuple[int, int, int]] = []
    if bpp == 8:
        for index in range(256):
            start = 14 + dib_size + index * 4
            chunk = data[start : start + 4]
            if len(chunk) < 4:
                break
            palette.append((chunk[2], chunk[1], chunk[0]))
    row_size = ((width * bpp + 31) // 32) * 4
    if pixel_offset + row_size * height > len(data):
        raise _MediaError("BMP 像素数据被截断")
    pixels: list[tuple[int, int, int, int]] = []
    for y in range(height):
        source_y = y if top_down else height - 1 - y
        start = pixel_offset + source_y * row_size
        row = data[start : start + row_size]
        if bpp == 24:
            for x in range(width):
                index = x * 3
                pixels.append((row[index + 2], row[index + 1], row[index], 255))
        elif bpp == 32:
            for x in range(width):
                index = x * 4
                pixels.append((row[index + 2], row[index + 1], row[index], row[index + 3]))
        elif bpp == 8:
            for x in range(width):
                index = row[x]
                red, green, blue = palette[index] if index < len(palette) else (0, 0, 0)
                pixels.append((red, green, blue, 255))
        elif bpp in (1, 4):
            raise _MediaError(f"该变体不支持：BMP {bpp}bpp（先转成 24bpp）")
        else:
            raise _MediaError(f"该变体不支持：BMP {bpp}bpp")
    return {
        "width": width,
        "height": height,
        "bpp": bpp,
        "compression": compression,
        "palette": palette,
        "pixels": pixels,
        "pixel_offset": pixel_offset,
        "file_size": file_size,
    }


# ---------------------------------------------------------------------------
# JPEG：SOFn / APP1 EXIF / TIFF IFD
# ---------------------------------------------------------------------------
_SOF_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}


def _jpeg_parse(data: bytes) -> dict[str, Any]:
    if data[:2] != b"\xff\xd8":
        raise _MediaError("不是合法 JPEG（缺 SOI）")
    pos = 2
    info: dict[str, Any] = {"width": 0, "height": 0, "precision": 0, "components": 0, "progressive": False,
                            "exif": b"", "markers": 0}
    while pos + 1 < len(data):
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        pos += 2
        if marker in (0xD8, 0xD9):  # SOI/EOI
            continue
        if marker == 0xDA:  # SOS：后面是压缩数据，尺寸信息已拿到
            break
        if pos + 2 > len(data):
            break
        length = struct.unpack(">H", data[pos : pos + 2])[0]
        if length < 2 or pos + length > len(data):
            raise _MediaError("JPEG 段长度非法（文件可能损坏）")
        payload = data[pos + 2 : pos + length]
        if marker in _SOF_MARKERS:
            if len(payload) < 6:
                raise _MediaError("JPEG SOF 段长度不足")
            precision = payload[0]
            height, width = struct.unpack(">HH", payload[1:5])
            components = payload[5]
            info.update(
                {
                    "precision": precision,
                    "height": height,
                    "width": width,
                    "components": components,
                    "progressive": marker == 0xC2 or marker in (0xC6, 0xCA, 0xCE),
                    "sof_marker": f"SOF{marker - 0xC0}",
                }
            )
        elif marker == 0xE1 and payload[:6] in (b"Exif\x00\x00", b"exif\x00\x00"):
            info["exif"] = payload[6:]
        elif marker in (0xE0, 0xE2, 0xED):
            pass
        info["markers"] += 1
        pos += length
    if not info["width"] or not info["height"]:
        raise _MediaError("JPEG 缺 SOFn 尺寸信息（文件可能损坏）")
    return info


_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}
_TAG_NAMES = {
    0x010F: "make",
    0x0110: "model",
    0x0112: "orientation",
    0x011A: "x_resolution",
    0x011B: "y_resolution",
    0x0131: "software",
    0x0132: "datetime",
    0x8769: "exif_ifd",
    0x829A: "exposure_time",
    0x829D: "fnumber",
    0x8827: "iso",
    0x9003: "datetime_original",
    0x920A: "focal_length",
    0x9286: "user_comment",
    0xA002: "pixel_x_dimension",
    0xA003: "pixel_y_dimension",
    0x010E: "image_description",
}


def _tiff_tags(data: bytes) -> dict[str, Any]:
    """解析 TIFF/EXIF IFD（只取白名单字段，容错失败）。"""
    if len(data) < 8:
        raise _MediaError("EXIF 数据过短（<8 字节）")
    endian = data[:2]
    if endian == b"II":
        order = "<"
    elif endian == b"MM":
        order = ">"
    else:
        raise _MediaError("EXIF 字节序非法（既非 II 也非 MM）")
    magic = struct.unpack(order + "H", data[2:4])[0]
    if magic != 42:
        raise _MediaError("EXIF TIFF 魔数非法（应为 42）")
    result: dict[str, Any] = {}
    visited: set[int] = set()

    def read_ifd(offset: int) -> int:
        if offset <= 0 or offset + 2 > len(data) or offset in visited:
            return 0
        visited.add(offset)
        count = struct.unpack(order + "H", data[offset : offset + 2])[0]
        next_offset = 0
        for index in range(min(count, 128)):
            entry_offset = offset + 2 + index * 12
            if entry_offset + 12 > len(data):
                break
            tag, kind, count_value = struct.unpack(order + "HHI", data[entry_offset : entry_offset + 8])
            value_offset = entry_offset + 8
            size = _TYPE_SIZES.get(kind, 0) * count_value
            if size <= 4:
                raw_value = data[value_offset : value_offset + 4]
            elif value_offset + 4 > len(data):
                continue
            else:
                pointer = struct.unpack(order + "I", data[value_offset : value_offset + 4])[0]
                raw_value = data[pointer : pointer + size]
            name = _TAG_NAMES.get(tag)
            if name == "exif_ifd":
                try:
                    read_ifd(struct.unpack(order + "I", raw_value[:4])[0])
                except (struct.error, IndexError):
                    pass
                continue
            if name and name not in result:
                parsed = _decode_tiff_value(order, kind, count_value, raw_value)
                if parsed not in (None, ""):
                    result[name] = parsed
        if offset + 2 + count * 12 + 4 <= len(data):
            next_offset = struct.unpack(order + "I", data[offset + 2 + count * 12 : offset + 6 + count * 12])[0]
        return next_offset

    read_ifd(struct.unpack(order + "I", data[4:8])[0])
    return result


def _decode_tiff_value(order: str, kind: int, count: int, raw: bytes) -> Any:
    try:
        if kind in (1, 7):
            return raw[:count].decode("latin-1", "replace").strip("\x00")
        if kind == 2:
            return raw[:count].decode("utf-8", "replace").strip("\x00").strip()
        if kind == 3:
            return [struct.unpack(order + "H", raw[index : index + 2])[0] for index in range(0, min(len(raw), count * 2), 2)][0] if count == 1 else [
                struct.unpack(order + "H", raw[index : index + 2])[0] for index in range(0, min(len(raw), count * 2), 2)
            ]
        if kind == 4:
            values = [struct.unpack(order + "I", raw[index : index + 4])[0] for index in range(0, min(len(raw), count * 4), 4)]
            return values[0] if count == 1 else values
        if kind == 5:
            values = []
            for index in range(0, min(len(raw), count * 8), 8):
                numerator, denominator = struct.unpack(order + "II", raw[index : index + 8])
                values.append(numerator / denominator if denominator else 0)
            return values[0] if count == 1 else values
        if kind == 9:
            values = [struct.unpack(order + "i", raw[index : index + 4])[0] for index in range(0, min(len(raw), count * 4), 4)]
            return values[0] if count == 1 else values
        if kind == 10:
            values = []
            for index in range(0, min(len(raw), count * 8), 8):
                numerator, denominator = struct.unpack(order + "ii", raw[index : index + 8])
                values.append(numerator / denominator if denominator else 0)
            return values[0] if count == 1 else values
    except struct.error:
        return None
    return None


def _format_exif(tags: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    mapping = [
        ("make", "厂商"),
        ("model", "型号"),
        ("datetime_original", "拍摄时间"),
        ("datetime", "修改时间"),
        ("orientation", "方向"),
        ("exposure_time", "曝光(s)"),
        ("fnumber", "光圈"),
        ("iso", "ISO"),
        ("focal_length", "焦距(mm)"),
        ("pixel_x_dimension", "像素宽"),
        ("pixel_y_dimension", "像素高"),
        ("software", "软件"),
        ("user_comment", "备注"),
        ("author", "作者"),
        ("artist", "作者"),
        ("title", "标题"),
        ("description", "描述"),
        ("comment", "注释"),
        ("copyright", "版权"),
    ]
    seen: set[str] = set()
    for key, label in mapping:
        value = tags.get(key)
        if value in (None, ""):
            continue
        seen.add(key)
        if isinstance(value, float):
            value = f"{value:g}"
        lines.append(f"{label}：{R.clip(value, 60)}")
    # 未在映射表里的键**不许丢**：PNG 的 tEXt/iTXt 是任意键名（Author/Software/自定义），
    # 只输出白名单会导致"明明有元数据却报没有可读字段"（第 36 轮实测的缺陷）。
    extras = [
        (str(key), value) for key, value in tags.items()
        if key not in seen and value not in (None, "", b"") and not str(key).startswith("_")
    ]
    for key, value in extras[:12]:
        if isinstance(value, float):
            value = f"{value:g}"
        lines.append(f"{key}：{R.clip(value, 60)}")
    if len(extras) > 12:
        lines.append(f"…另有 {len(extras) - 12} 个字段未列出")
    return lines


# ---------------------------------------------------------------------------
# 主色统计
# ---------------------------------------------------------------------------
def _top_colors(pixels: Iterable[tuple[int, ...]], *, limit: int = MAX_PALETTE) -> list[tuple[str, int]]:
    """统计主色：**跳过完全透明的像素**（alpha=0 的颜色肉眼看不到，算进主色是错的）。

    第 36 轮实测：一张 3×1 的 RGBA 图里有一个 alpha=0 的蓝像素，结果 `#0000FF` 被列成主色。
    对"这张图主色是什么"这种问题，那等于给出一个不存在的颜色。
    """
    counts: dict[tuple[int, int, int], int] = {}
    for pixel in pixels:
        if len(pixel) > 3 and int(pixel[3]) == 0:
            continue  # 全透明：不计入主色
        key = (int(pixel[0]), int(pixel[1]), int(pixel[2]))
        if len(counts) < 4096 or key in counts:
            counts[key] = counts.get(key, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return [(f"#{red:02X}{green:02X}{blue:02X}", count) for (red, green, blue), count in ordered[:limit]]


def _pil_module() -> Any | None:
    """可选的 Pillow（只有 venv 里装了才有；核心逻辑不依赖）。"""
    if not optdep.has("PIL"):
        return None
    return optdep.load("PIL")


# ---------------------------------------------------------------------------
# handlers：info / exif / hash
# ---------------------------------------------------------------------------
def _info(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, data, why = _read_bytes(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"info","path":"图片.png"}')
    fmt = sniff_format(data)
    if fmt == "unknown":
        return R.fail(f"无法识别图片格式（前 8 字节：{data[:8].hex()}）", next_="支持 PNG/JPEG/GIF/BMP；其它格式需先转码")
    if fmt == "png":
        png = _png_chunks(data)
        color = int(png.get("color_type") or 0)
        lines = [_png_header_text(png), f"文件：{R.rel(path)}（{R.size(len(data))}）"]
        if png.get("dpi"):
            lines.append(f"DPI：{png['dpi'][0]}x{png['dpi'][1]}")
        if png.get("text"):
            lines.extend(f"{key}：{R.clip(value, 40)}" for key, value in list(png["text"].items())[:3])
        return R.ok(
            f"{_fmt_name(fmt)} {png['width']}x{png['height']}（{_COLOR_NAMES.get(color, '未知色型')}，{png.get('bit_depth')}bit）",
            key=lines, data={"format": fmt, "width": png["width"], "height": png["height"],
                             "bit_depth": png.get("bit_depth"), "color_type": color,
                             "interlace": png.get("interlace"), "bytes": len(data), "path": str(path)},
        )
    if fmt == "jpeg":
        jpeg = _jpeg_parse(data)
        mode = f"{jpeg['components']}通道 {jpeg['precision']}bit" + (" progressive" if jpeg["progressive"] else "")
        lines = [f"{_fmt_name(fmt)} {jpeg['width']}x{jpeg['height']}", mode,
                 f"文件：{R.rel(path)}（{R.size(len(data))}）"]
        if jpeg["exif"]:
            lines.append("含 EXIF（用 sub=exif 查看）")
        return R.ok(
            f"JPEG {jpeg['width']}x{jpeg['height']}（{mode}）",
            key=lines, data={"format": fmt, "width": jpeg["width"], "height": jpeg["height"],
                             "precision": jpeg["precision"], "components": jpeg["components"],
                             "progressive": jpeg["progressive"], "has_exif": bool(jpeg["exif"]), "bytes": len(data)},
        )
    if fmt == "gif":
        gif = _gif_parse(data)
        lines = [f"GIF {gif['width']}x{gif['height']}", f"帧数：{gif['frames']}",
                 f"透明色：{'有' if gif['transparent'] else '无'}", f"文件：{R.rel(path)}（{R.size(len(data))}）"]
        return R.ok(
            f"GIF {gif['width']}x{gif['height']}，{gif['frames']} 帧",
            key=lines, data={"format": fmt, "width": gif["width"], "height": gif["height"],
                             "frames": gif["frames"], "transparent": gif["transparent"],
                             "palette_entries": len(gif["global_palette"]), "bytes": len(data)},
        )
    bmp = _bmp_parse(data)
    lines = [f"BMP {bmp['width']}x{bmp['height']}", f"位深：{bmp['bpp']}bpp，压缩：{bmp['compression']}",
             f"文件：{R.rel(path)}（{R.size(len(data))}）"]
    return R.ok(
        f"BMP {bmp['width']}x{bmp['height']}（{bmp['bpp']}bpp）",
        key=lines, data={"format": fmt, "width": bmp["width"], "height": bmp["height"],
                         "bpp": bmp["bpp"], "compression": bmp["compression"], "bytes": len(data)},
    )


def _exif(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, data, why = _read_bytes(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"exif","path":"photo.jpg"}')
    fmt = sniff_format(data)
    tags: dict[str, Any] = {}
    if fmt == "jpeg":
        jpeg = _jpeg_parse(data)
        if not jpeg["exif"]:
            return R.fail("该 JPEG 没有 APP1 EXIF 元数据", next_="用 sub=info 看尺寸；EXIF 需原始照片文件")
        tags = _tiff_tags(jpeg["exif"])
    elif fmt == "png":
        png = _png_chunks(data)
        if png.get("exif"):
            tags = _tiff_tags(png["exif"])
        if png.get("text"):
            for key, value in png["text"].items():
                tags.setdefault(key.lower(), value)
        if not tags:
            return R.fail("该 PNG 没有 eXIf/tEXt 元数据", next_="用 sub=info 看基本信息")
    else:
        return R.fail(f"{_fmt_name(fmt)} 不支持 EXIF（JPEG/PNG 才有）", next_="用 sub=info/sub=palette")
    lines = _format_exif(tags)
    if not lines:
        return R.fail("EXIF 中没有可读字段（可能是压缩/损坏）", next_="用 sub=hash 做指纹，或换原图")
    return R.ok(
        f"读到 {len(lines)} 个 EXIF 字段（{_fmt_name(fmt)}）",
        key=lines,
        data={"format": fmt, "tags": tags, "tag_count": len(tags)},
    )


def _hash(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, why = _read_target(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"hash","path":"图片.png"}')
    algo = str(params.get("algo") or "sha256").lower()
    if algo not in ("sha256", "sha1", "md5", "blake2b"):
        return R.fail(f"不支持的算法：{algo}", next_="可选 sha256/sha1/md5/blake2b")
    try:
        size = path.stat().st_size
        digest = hashlib.new(algo)
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        return R.fail(f"计算指纹失败：{exc}", next_="确认文件可读")
    hexdigest = digest.hexdigest()
    return R.ok(
        f"{algo}={hexdigest[:16]}…（{R.size(size)}）",
        key=[f"文件：{R.rel(path)}", f"大小：{R.size(size)}", f"{algo}：{hexdigest}"],
        data={"algo": algo, "digest": hexdigest, "size": size, "path": str(path)},
    )


# ---------------------------------------------------------------------------
# handlers：palette
# ---------------------------------------------------------------------------
def _palette(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, data, why = _read_bytes(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"palette","path":"图片.png"}')
    limit = safety.clamp_int(params.get("limit"), MAX_PALETTE, minimum=1, maximum=32)
    fmt = sniff_format(data)
    if fmt == "png":
        png = _png_chunks(data)
        width, height, _channels, pixels = _png_pixels(data, png)
    elif fmt == "gif":
        gif = _gif_parse(data)
        pixels = gif["pixels"]
        if not pixels:
            return R.fail("GIF 缺少全局色表/像素，无法统计主色", next_="用 sub=info 看基本信息", data={"frames": gif["frames"]})
        width, height = gif["width"], gif["height"]
    elif fmt == "bmp":
        bmp = _bmp_parse(data)
        pixels = bmp["pixels"]
        width, height = bmp["width"], bmp["height"]
    elif fmt == "jpeg":
        pil = _pil_module()
        if pil is None:
            return R.fail(
                "JPEG 主色需要解码 DCT：纯 stdlib 不支持",
                next_="装 Pillow 后重试：pip install pillow（PNG/GIF/BMP 主色纯 stdlib 可跑）",
            )
        try:
            with pil.Image.open(path) as image:
                rgb = image.convert("RGB")
                width, height = rgb.size
                pixels = [pixel + (255,) for pixel in rgb.getdata()]
        except Exception as exc:  # noqa: BLE001 - PIL 解码失败也要可读
            return R.fail(f"PIL 解码 JPEG 失败：{exc}", next_="确认图片完整；或用 sub=info")
    else:
        return R.fail(f"无法识别图片格式（{data[:8].hex()}）", next_="支持 PNG/JPEG/GIF/BMP")
    colors = _top_colors(pixels, limit=limit)
    if not colors:
        return R.fail("没有可统计的像素", next_="用 sub=info 确认图片是否有效")
    total = max(1, len(pixels))
    # 全透明像素不计入主色（见 _top_colors），所以百分比分母要用"可见像素"，
    # 并且必须把"跳过了多少个"说出来——否则占比加起来不到 100%，用户会以为统计错了。
    visible = sum(1 for pixel in pixels if not (len(pixel) > 3 and int(pixel[3]) == 0))
    skipped = total - visible
    denominator = max(1, visible)
    rows = [[hex_value, str(count), R.pct(count, denominator)] for hex_value, count in colors]
    transparency = f"，其中 {R.num(skipped)} 个全透明已跳过" if skipped else ""
    return R.ok(
        f"主色 {len(colors)} 个（{_fmt_name(fmt)} {width}x{height}，共 {R.num(total)} 像素{transparency}）",
        key=[
            f"#1 {colors[0][0]}（{R.pct(colors[0][1], denominator)}）",
            *R.table(["颜色", "像素数", "占比"], rows, max_rows=limit, max_col=12),
        ],
        data={"format": fmt, "width": width, "height": height, "pixels": total,
              "visible_pixels": visible, "transparent_skipped": skipped,
              "colors": [{"hex": value, "count": count, "pct": round(count / denominator * 100, 2)}
                         for value, count in colors]},
    )


# ---------------------------------------------------------------------------
# 转换 / 缩放 / 裁剪
# ---------------------------------------------------------------------------
_EXT_FORMAT = {".png": "png", ".bmp": "bmp", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif"}


def _write_target(params: dict[str, Any], raw: Any) -> tuple[Path | None, str]:
    target, why = safety.resolve_write(raw, params)
    if target is None:
        return None, why
    return target, ""


def _png_encode(width: int, height: int, pixels: list[tuple[int, int, int, int]], *, alpha: bool) -> bytes:
    channels = 4 if alpha else 3
    color_type = 6 if alpha else 2
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter None
        for x in range(width):
            red, green, blue, alpha_value = pixels[y * width + x]
            raw.extend((red, green, blue))
            if alpha:
                raw.append(alpha_value)
    idat = zlib.compress(bytes(raw), 9)

    def chunk(ctype: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + ctype + body + struct.pack(">I", zlib.crc32(ctype + body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _bmp_encode(width: int, height: int, pixels: list[tuple[int, int, int, int]], *, alpha: bool) -> bytes:
    bpp = 32 if alpha else 24
    row_size = ((width * bpp + 31) // 32) * 4
    pixel_data = bytearray()
    for y in range(height - 1, -1, -1):  # bottom-up
        row = bytearray()
        for x in range(width):
            red, green, blue, alpha_value = pixels[y * width + x]
            row.extend((blue, green, red))
            if alpha:
                row.append(alpha_value)
        row.extend(b"\x00" * (row_size - len(row)))
        pixel_data.extend(row)
    header_size = 40
    offset = 14 + header_size
    file_size = offset + len(pixel_data)
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, offset)
    dib = struct.pack("<IiiHHIIiiII", header_size, width, height, 1, bpp, 0, len(pixel_data), 2835, 2835, 0, 0)
    return file_header + dib + bytes(pixel_data)


def _convert_stdlib(path: Path, data: bytes, source_fmt: str, target: Path) -> dict[str, Any]:
    """无 PIL 时只做 PNG↔BMP（同像素、无损）。"""
    target_fmt = _EXT_FORMAT.get(target.suffix.lower(), "")
    if not target_fmt:
        raise _MediaError(f"目标扩展名不支持：{target.suffix or '<无>'}", next_hint="用 .png/.bmp（无 PIL 时）或装 pillow")
    if source_fmt == target_fmt:
        raise _MediaError("源/目标格式相同，无需转换", next_hint="直接复制由 sub=convert 不做；改 out 扩展名")
    if source_fmt == "png" and target_fmt == "bmp":
        info = _png_chunks(data)
        width, height, _channels, pixels = _png_pixels(data, info)
        alpha = any(pixel[3] < 255 for pixel in pixels)
        target.write_bytes(_bmp_encode(width, height, pixels, alpha=alpha))
    elif source_fmt == "bmp" and target_fmt == "png":
        bmp = _bmp_parse(data)
        width, height, pixels = bmp["width"], bmp["height"], bmp["pixels"]
        alpha = bmp["bpp"] == 32 and any(pixel[3] < 255 for pixel in pixels)
        target.write_bytes(_png_encode(width, height, pixels, alpha=alpha))
    else:
        raise _MediaError(
            f"无 PIL 时只支持 PNG↔BMP 无损转换（当前 {source_fmt}→{target_fmt}）",
            next_hint="装 Pillow 后重试：pip install pillow",
        )
    return {"from": source_fmt, "to": target_fmt, "engine": "stdlib"}


def _convert(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, data, why = _read_bytes(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"convert","path":"a.png","out":"a.bmp"}')
    out_raw = params.get("out") or params.get("dest") or params.get("output")
    if not out_raw:
        return R.fail("缺少 out（转换后的文件路径）", next_='如 {"sub":"convert","path":"a.png","out":"a.bmp"}')
    target, why = _write_target(params, out_raw)
    if target is None:
        return R.fail(why, next_="out 必须在允许根内（CWD/DATA_DIR/params.workspace）")
    source_fmt = sniff_format(data)
    if source_fmt == "unknown":
        return R.fail(f"无法识别源图片格式（{data[:8].hex()}）", next_="支持 PNG/JPEG/GIF/BMP")
    pil = _pil_module()
    engine = "PIL"
    if pil is not None:
        try:
            with pil.Image.open(path) as image:
                image.load()
                fmt = _EXT_FORMAT.get(target.suffix.lower(), "PNG")
                converted = image.convert("RGBA") if image.mode in ("P", "LA", "RGBA") and fmt == "PNG" else image
                converted.save(target, format=fmt.upper() if fmt != "jpeg" else "JPEG")
        except Exception as exc:  # noqa: BLE001
            return R.fail(f"PIL 转换失败：{exc}", next_="确认源图完整、目标扩展名受支持")
    else:
        try:
            meta = _convert_stdlib(path, data, source_fmt, target)
        except _MediaError as exc:
            return R.fail(str(exc), next_=exc.next_hint)
        engine = meta["engine"]
        return R.ok(
            f"{source_fmt}→{target.suffix.lstrip('.').lower()} 无损转换完成（{R.size(target.stat().st_size)}）",
            key=[f"输出：{R.rel(target)}", "引擎：纯 stdlib（PNG↔BMP）"],
            next_="需要 JPEG/缩放/裁剪请装 pillow",
            data={"out": str(target), "engine": "stdlib", "bytes": target.stat().st_size},
        )
    return R.ok(
        f"{source_fmt}→{target.suffix.lstrip('.').lower()} 转换完成（{R.size(target.stat().st_size)}，PIL）",
        key=[f"输出：{R.rel(target)}", f"引擎：PIL {optdep.version('PIL')}"],
        data={"out": str(target), "engine": "pil", "bytes": target.stat().st_size},
    )


def _resize(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, data, why = _read_bytes(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"resize","path":"a.png","width":320,"out":"small.png"}')
    pil = _pil_module()
    if pil is None:
        return R.fail("缩放需要 Pillow（纯 stdlib 只做 PNG↔BMP 无损转换）", next_="装 pillow：pip install pillow")
    width = safety.clamp_int(params.get("width"), 0, minimum=0, maximum=20000)
    height = safety.clamp_int(params.get("height"), 0, minimum=0, maximum=20000)
    if not width and not height:
        scale = params.get("scale")
        try:
            scale_value = float(scale) if scale is not None else 0
        except (TypeError, ValueError):
            scale_value = 0
        if scale_value <= 0:
            return R.fail("缺少尺寸：给 width/height 或 scale（0<scale≤8）", next_='如 {"width":320} 或 {"scale":0.5}')
        with pil.Image.open(path) as image:
            width, height = image.width, image.height
        width, height = int(width * scale_value), int(height * scale_value)
    out_raw = params.get("out") or params.get("dest")
    if not out_raw:
        return R.fail("缺少 out（缩放后文件路径）", next_='如 {"sub":"resize","out":"small.png"}')
    target, why = _write_target(params, out_raw)
    if target is None:
        return R.fail(why, next_="out 必须在允许根内")
    try:
        with pil.Image.open(path) as image:
            resized = image.copy()
            resized.thumbnail((width, height) if width and height else (width or resized.width, height or resized.height))
            if width and height:
                resized = image.resize((width, height), pil.Image.Resampling.LANCZOS)
            fmt = _EXT_FORMAT.get(target.suffix.lower(), "PNG").upper()
            resized.save(target, format="JPEG" if fmt == "JPEG" else fmt)
            final_size = resized.size
    except Exception as exc:  # noqa: BLE001
        return R.fail(f"PIL 缩放失败：{exc}", next_="确认尺寸合法、目标扩展名受支持")
    return R.ok(
        f"缩放为 {final_size[0]}x{final_size[1]}（{R.size(target.stat().st_size)}）",
        key=[f"输出：{R.rel(target)}", f"引擎：PIL {optdep.version('PIL')}"],
        data={"out": str(target), "width": final_size[0], "height": final_size[1], "engine": "pil"},
    )


def _crop(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    path, data, why = _read_bytes(params, task)
    if path is None:
        return R.fail(why, next_='如 {"sub":"crop","path":"a.png","box":[0,0,100,100],"out":"c.png"}')
    pil = _pil_module()
    if pil is None:
        return R.fail("裁剪需要 Pillow（纯 stdlib 只做 PNG↔BMP 无损转换）", next_="装 pillow：pip install pillow")
    box = params.get("box") or params.get("region")
    if isinstance(box, str):
        parts = re.split(r"[,\sx]+", box.strip())
        try:
            box = [int(float(part)) for part in parts if part]
        except ValueError:
            return R.fail(f"裁剪区域格式非法：{box!r}", next_="box=[x,y,w,h] 或 'x,y,w,h'")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        if all(params.get(key) is not None for key in ("x", "y", "w", "h")):
            box = [params["x"], params["y"], params["w"], params["h"]]
        else:
            return R.fail("缺少裁剪区域：box=[x,y,w,h] 或 x/y/w/h", next_='如 {"box":[0,0,200,200]}')
    try:
        x, y, w, h = [int(float(value)) for value in box]
    except (TypeError, ValueError):
        return R.fail(f"裁剪坐标不是数字：{box!r}", next_="box=[x,y,w,h] 四个整数")
    if w <= 0 or h <= 0:
        return R.fail(f"裁剪宽高必须 >0（w={w}, h={h}）", next_="给正数宽高")
    out_raw = params.get("out") or params.get("dest")
    if not out_raw:
        return R.fail("缺少 out（裁剪后文件路径）", next_='如 {"sub":"crop","out":"crop.png"}')
    target, why = _write_target(params, out_raw)
    if target is None:
        return R.fail(why, next_="out 必须在允许根内")
    try:
        with pil.Image.open(path) as image:
            cropped = image.crop((x, y, x + w, y + h))
            fmt = _EXT_FORMAT.get(target.suffix.lower(), "PNG").upper()
            cropped.save(target, format="JPEG" if fmt == "JPEG" else fmt)
    except Exception as exc:  # noqa: BLE001
        return R.fail(f"PIL 裁剪失败：{exc}", next_="确认区域在图内、目标扩展名受支持")
    return R.ok(
        f"裁剪 {w}x{h} → {R.rel(target)}（{R.size(target.stat().st_size)}）",
        key=[f"区域：x={x},y={y},{w}x{h}", f"输出：{R.rel(target)}"],
        data={"out": str(target), "box": [x, y, w, h], "engine": "pil"},
    )


# ---------------------------------------------------------------------------
# SVG 图表（纯 stdlib；确定性、无外部依赖）
# ---------------------------------------------------------------------------
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xml_escape(text: Any) -> str:
    raw = _INVALID_XML.sub("", str(text or ""))
    return (
        raw.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _chart_data(params: dict[str, Any]) -> list[tuple[str, float, float]]:
    """把 params.data 归一成 [(label, value, x)]；支持数字 / {label,value} / [x,y]。"""
    raw = params.get("data")
    if isinstance(raw, str):
        try:
            import json

            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise _MediaError("缺少图表数据：data=[3,5,2] 或 [{label,value}]", next_hint='如 {"sub":"chart","kind":"bar","data":[3,5,2]}')
    labels = params.get("labels")
    if isinstance(labels, str):
        labels = [part.strip() for part in labels.split(",")]
    out: list[tuple[str, float, float]] = []
    for index, item in enumerate(raw):
        label = ""
        x_value = float(index)
        if isinstance(item, dict):
            label = str(item.get("label") or item.get("name") or "")
            value = item.get("value", item.get("y", 0))
            x_value = float(item.get("x", index) or 0)
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            label = str(item[2]) if len(item) > 2 else ""
            x_value, value = item[0], item[1]
        else:
            value = item
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise _MediaError(f"第 {index + 1} 个数据不是数字：{value!r}", next_hint="data 里只能放数字/含 value 的对象")
        if math.isnan(number) or math.isinf(number):
            raise _MediaError(f"第 {index + 1} 个数据不是有限数：{value!r}")
        if not label and isinstance(labels, (list, tuple)) and index < len(labels):
            label = str(labels[index])
        out.append((label or str(index + 1), number, x_value))
    return out


def _nice_max(value: float, ticks: int = 5) -> tuple[float, float]:
    """返回 (上界, 步长)：把最大值向上取整到「好看」的刻度。"""
    if value <= 0:
        return 1.0, 0.2
    raw_step = value / ticks
    magnitude = 10 ** math.floor(math.log10(raw_step))
    for factor in (1, 2, 2.5, 5, 10):
        step = factor * magnitude
        if step * ticks >= value:
            return step * ticks, step
    return magnitude * 10 * ticks, magnitude * 10


def _chart_svg(params: dict[str, Any]) -> dict[str, Any]:
    kind = str(params.get("kind") or "bar").strip().lower()
    if kind not in ("bar", "line", "pie", "scatter"):
        raise _MediaError(f"不支持的图表类型：{kind}", next_hint="kind 可选 bar/line/pie/scatter")
    points = _chart_data(params)
    width = safety.clamp_int(params.get("width"), DEFAULT_CHART_WIDTH, minimum=240, maximum=2000)
    height = safety.clamp_int(params.get("height"), DEFAULT_CHART_HEIGHT, minimum=180, maximum=1200)
    title = str(params.get("title") or f"{kind} chart")
    legend = str(params.get("legend") or params.get("series") or "数值")
    margin_left, margin_right, margin_top, margin_bottom = 58, 24, 52, 46
    plot_width = max(40, width - margin_left - margin_right)
    plot_height = max(40, height - margin_top - margin_bottom)
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{_xml_escape(title)}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#FFFFFF"/>',
        f'<text x="{margin_left}" y="28" font-family="sans-serif" font-size="16" fill="#0F172A">{_xml_escape(title)}</text>',
    ]
    if kind == "pie":
        total = sum(value for _label, value, _x in points if value > 0)
        if total <= 0:
            raise _MediaError("饼图数据必须至少有一个正数", next_hint="data 里放正数")
        center_x, center_y = margin_left + plot_width / 2, margin_top + plot_height / 2 - 10
        radius = max(20.0, min(plot_width, plot_height) / 2 - 20)
        cursor = -math.pi / 2
        for index, (label, value, _x) in enumerate(points):
            if value <= 0:
                continue
            angle = value / total * math.tau
            end = cursor + angle
            large = 1 if angle > math.pi else 0
            x1, y1 = center_x + radius * math.cos(cursor), center_y + radius * math.sin(cursor)
            x2, y2 = center_x + radius * math.cos(end), center_y + radius * math.sin(end)
            color = CHART_COLORS[index % len(CHART_COLORS)]
            parts.append(
                f'<path d="M {center_x:.1f} {center_y:.1f} L {x1:.1f} {y1:.1f} '
                f'A {radius:.1f} {radius:.1f} 0 {large} 1 {x2:.1f} {y2:.1f} Z" fill="{color}" stroke="#FFFFFF" stroke-width="1"/>'
            )
            middle = (cursor + end) / 2
            label_x = center_x + (radius + 12) * math.cos(middle)
            label_y = center_y + (radius + 12) * math.sin(middle)
            text = f"{label} {R.pct(value, total)}"
            parts.append(
                f'<text x="{label_x:.1f}" y="{label_y:.1f}" font-family="sans-serif" font-size="11" '
                f'fill="#334155" text-anchor="middle">{_xml_escape(text)}</text>'
            )
            cursor = end
        legend_x = margin_left + plot_width - 160
        legend_y = margin_top + 8
        for index, (label, value, _x) in enumerate(points[:10]):
            color = CHART_COLORS[index % len(CHART_COLORS)]
            row = legend_y + index * 18
            parts.append(f'<rect x="{legend_x}" y="{row - 9}" width="10" height="10" fill="{color}"/>')
            parts.append(
                f'<text x="{legend_x + 16}" y="{row}" font-family="sans-serif" font-size="11" fill="#334155">'
                f"{_xml_escape(label)}（{R.num(value)}）</text>"
            )
        parts.append("</svg>")
        return {"svg": "\n".join(parts), "points": len(points), "width": width, "height": height, "kind": kind, "title": title}

    values = [value for _label, value, _x in points]
    x_values = [x for _label, _value, x in points] if kind == "scatter" else [float(index) for index in range(len(points))]
    max_y = max(values + [0.0])
    min_y = min(values + [0.0])
    y_top = _nice_max(max(max_y, 0.0))[0]
    y_bottom = 0.0 if min_y >= 0 else -_nice_max(abs(min_y))[0]
    y_span = y_top - y_bottom or 1.0
    x_min, x_max = min(x_values), max(x_values)
    x_span = (x_max - x_min) or 1.0

    def map_x(value: float) -> float:
        if kind == "bar":
            return margin_left + (value + 0.5) / max(1, len(points)) * plot_width
        return margin_left + (value - x_min) / x_span * plot_width

    def map_y(value: float) -> float:
        return margin_top + (y_top - value) / y_span * plot_height

    # 坐标轴 + Y 刻度
    parts.append(f'<line x1="{margin_left}" y1="{margin_top}" x2="{margin_left}" y2="{margin_top + plot_height}" stroke="#94A3B8" stroke-width="1"/>')
    parts.append(
        f'<line x1="{margin_left}" y1="{margin_top + plot_height}" x2="{margin_left + plot_width}" '
        f'y2="{margin_top + plot_height}" stroke="#94A3B8" stroke-width="1"/>'
    )
    step = (y_top - y_bottom) / 5 or 1
    for tick in range(6):
        value = y_bottom + step * tick
        y = map_y(value)
        parts.append(
            f'<line x1="{margin_left - 4}" y1="{y:.1f}" x2="{margin_left + plot_width}" y2="{y:.1f}" '
            f'stroke="#E2E8F0" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{margin_left - 8}" y="{y + 4:.1f}" font-family="sans-serif" font-size="10" '
            f'fill="#64748B" text-anchor="end">{R.num(value)}</text>'
        )
    if kind == "bar":
        slot = plot_width / max(1, len(points))
        bar_width = max(6.0, slot * 0.62)
        for index, (label, value, _x) in enumerate(points):
            x = margin_left + index * slot + (slot - bar_width) / 2
            y = map_y(max(0.0, value))
            bar_height = abs(map_y(value) - map_y(0.0))
            color = CHART_COLORS[index % len(CHART_COLORS)]
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_width:.1f}" height="{bar_height:.1f}" fill="{color}"/>')
            parts.append(
                f'<text x="{x + bar_width / 2:.1f}" y="{margin_top + plot_height + 16}" font-family="sans-serif" '
                f'font-size="11" fill="#334155" text-anchor="middle">{_xml_escape(label)}</text>'
            )
            parts.append(
                f'<text x="{x + bar_width / 2:.1f}" y="{y - 4:.1f}" font-family="sans-serif" font-size="10" '
                f'fill="#334155" text-anchor="middle">{R.num(value)}</text>'
            )
    elif kind == "line":
        coordinates = " ".join(f"{map_x(x):.1f},{map_y(value):.1f}" for (_label, value, x) in points)
        parts.append(f'<polyline points="{coordinates}" fill="none" stroke="{CHART_COLORS[0]}" stroke-width="2"/>')
        for index, (label, value, x) in enumerate(points):
            parts.append(f'<circle cx="{map_x(x):.1f}" cy="{map_y(value):.1f}" r="3.5" fill="{CHART_COLORS[0]}"/>')
            parts.append(
                f'<text x="{map_x(x):.1f}" y="{margin_top + plot_height + 16}" font-family="sans-serif" '
                f'font-size="11" fill="#334155" text-anchor="middle">{_xml_escape(label)}</text>'
            )
    else:  # scatter
        for index, (label, value, x) in enumerate(points):
            color = CHART_COLORS[index % len(CHART_COLORS)]
            parts.append(f'<circle cx="{map_x(x):.1f}" cy="{map_y(value):.1f}" r="5" fill="{color}" fill-opacity="0.85"/>')
            if label and label != str(index + 1):
                parts.append(
                    f'<text x="{map_x(x) + 7:.1f}" y="{map_y(value) - 6:.1f}" font-family="sans-serif" '
                    f'font-size="10" fill="#334155">{_xml_escape(label)}</text>'
                )
        parts.append(
            f'<text x="{margin_left + plot_width}" y="{margin_top + plot_height + 30}" font-family="sans-serif" '
            f'font-size="10" fill="#64748B" text-anchor="end">x: {R.num(x_min)} ~ {R.num(x_max)}</text>'
        )
    # 图例（单系列）
    legend_x = margin_left + 8
    legend_y = margin_top + 14
    parts.append(f'<rect x="{legend_x}" y="{legend_y - 9}" width="12" height="12" fill="{CHART_COLORS[0]}"/>')
    parts.append(
        f'<text x="{legend_x + 18}" y="{legend_y}" font-family="sans-serif" font-size="11" fill="#334155">'
        f"{_xml_escape(legend)}</text>"
    )
    parts.append("</svg>")
    return {"svg": "\n".join(parts), "points": len(points), "width": width, "height": height, "kind": kind, "title": title}


def _chart(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    try:
        chart = _chart_svg(params)
    except _MediaError:
        raise
    out_raw = params.get("out") or params.get("path") or params.get("output")
    if not out_raw:
        # 默认输出到 DATA_DIR（允许根内），用内容哈希保证确定性
        digest = hashlib.sha256(chart["svg"].encode("utf-8")).hexdigest()[:10]
        out_raw = Path(paths.DATA_DIR) / "kit_charts" / f"chart_{digest}.svg"
    target, why = _write_target(params, out_raw)
    if target is None:
        return R.fail(why, next_="out 必须在允许根内（CWD/DATA_DIR/params.workspace）")
    try:
        target.write_bytes(chart["svg"].encode("utf-8"))
    except OSError as exc:
        return R.fail(f"写入 SVG 失败：{exc}", next_="检查输出目录权限")
    size = target.stat().st_size
    return R.ok(
        f"生成 {chart['kind']} 图（{chart['points']} 点）→ {R.rel(target)}",
        key=[
            f"输出：{R.rel(target)}（{chart['width']}x{chart['height']}，{R.size(size)}）",
            f"标题：{R.clip(chart['title'], 60)}",
            "纯 stdlib SVG（无 matplotlib）",
        ],
        data={"out": str(target), "kind": chart["kind"], "points": chart["points"],
              "width": chart["width"], "height": chart["height"], "bytes": size},
    )


_SUB = {
    "info": _info,
    "exif": _exif,
    "convert": _convert,
    "resize": _resize,
    "crop": _crop,
    "palette": _palette,
    "chart": _chart,
    "hash": _hash,
}

__all__ = ["SPEC", "run", "sniff_format", "CHART_COLORS"]
