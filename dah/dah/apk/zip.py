"""dah/apk/zip.py — 纯 stdlib 的 APK(ZIP) 读写、无损重建、strip_sig、zipalign 对齐。

为什么自己写而不是用 ``zipfile``：APK 需要三件 ``zipfile`` 不直接给的能力——

1. **无损重建**：原样搬运未变更条目的 local header 与压缩字节（不做二次压缩），
   这样「无变更 → 重建」的输出可以与原文件逐字节一致，CRC 全部不变；
2. **strip_sig**：删掉 v1 签名条目（``META-INF/*.SF|*.RSA|*.DSA|*.EC|MANIFEST.MF``）
   与中央目录前的 APK Signing Block（v2/v3 签名块）；
3. **zipalign 对齐**：把 STORE（不压缩）条目的**数据起始偏移**按页对齐（.so 需 4096/16384），
   用 local header extra field 填充实现真实对齐（而不是只在 Central Directory 里改字段）。

安全/边界：
- 只读写调用方传入的路径，不扫目录、不联网；import 期零 I/O；
- 不支持 ZIP64（>65535 条目或 >4GB）与加密条目，遇到就抛 :class:`ApkError` 并说明原因；
- 重建时若保留旧签名块（``strip_sig=False``）且内容有变更，签名必然失效（需重新签名）。
"""

from __future__ import annotations

import io
import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "ApkError",
    "NotAnApkError",
    "EntryNotFound",
    "ZipEntry",
    "Archive",
    "open_apk",
    "read_archive",
    "read_entry",
    "extract",
    "replace",
    "is_signature_entry",
    "streaming_allowed",
    "METHOD_STORE",
    "METHOD_DEFLATE",
    "DEFAULT_PAGE_SIZE",
]

#: ZIP 结构签名。
LOCAL_SIG = b"PK\x03\x04"
CENTRAL_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"
ZIP64_EOCD_SIG = b"PK\x06\x06"
SIG_BLOCK_MAGIC = b"APK Sig Block 42"

METHOD_STORE = 0
METHOD_DEFLATE = 8

#: zipalign 页大小：.so 在 16KB 页设备上必须 16384 对齐；普通资源 4 字节即可。
DEFAULT_PAGE_SIZE = 16384
#: 对齐用的 extra field id（与 Android zipalign 一致：0xd935）。
ALIGN_EXTRA_ID = 0xD935
#: deflate 压缩级别（确定性：固定 6，不用 Z_DEFAULT 以外的策略）。
DEFLATE_LEVEL = 6
#: v1 签名相关条目（大小写不敏感；APK 里也可能出现小写扩展名）。
_SIGNATURE_ENTRY_RE = re.compile(
    r"^META-INF/(?:MANIFEST\.MF|[^/]+\.(?:SF|RSA|DSA|EC))$",
    re.IGNORECASE,
)
_SO_SUFFIXES = (".so",)


class ApkError(Exception):
    """APK 处理失败基类（上层 ops 会转成 ``ok=False`` + ``next``）。"""


class NotAnApkError(ApkError):
    """文件不是可解析的 ZIP/APK。"""


class EntryNotFound(ApkError):
    """请求的条目不存在。"""


def is_signature_entry(name: str) -> bool:
    """是否 v1(JAR) 签名条目（strip_sig 要删的就是这些）。"""
    return bool(_SIGNATURE_ENTRY_RE.match(str(name)))


def streaming_allowed() -> bool:
    """平台是否支持流式读取（APK 安装时若 zip 有 data descriptor 可能被拒）。

    Android 要求 APK 不使用 data descriptor（即 local header 里写明 crc/大小），
    这样安装器才能 mmap 直读；本模块重建时始终关闭 bit 3。
    """
    return True


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ZipEntry:
    """一个 APK 条目的「结论级」信息（对外展示用）。"""

    name: str
    file_size: int
    compress_size: int
    method: int
    crc: int
    date_time: tuple[int, int, int, int, int, int]
    header_offset: int

    @property
    def ratio(self) -> float:
        """压缩率（0~1；STORE 条目为 1）。"""
        if self.file_size <= 0:
            return 0.0
        return self.compress_size / self.file_size

    @property
    def stored(self) -> bool:
        return self.method == METHOD_STORE

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "file_size": self.file_size,
            "compress_size": self.compress_size,
            "method": self.method,
            "crc": f"{self.crc:08x}",
            "date_time": list(self.date_time),
            "header_offset": self.header_offset,
        }


@dataclass(slots=True)
class _Material:
    """条目在文件里的原始字节材料（重建时原样搬运，保证无损）。"""

    entry: ZipEntry
    name_bytes: bytes
    local_extra: bytes
    data: bytes
    descriptor: bytes
    version_made_by: int
    version_needed: int
    flags: int
    internal_attr: int
    external_attr: int
    cd_extra: bytes
    cd_comment: bytes


@dataclass(slots=True)
class Archive:
    """解析后的 APK：条目 + 原始字节 + 签名块 + 原始布局间隙。"""

    path: Path
    raw: bytes
    entries: list[ZipEntry]
    materials: list[_Material]
    comment: bytes
    cd_offset: int
    cd_size: int
    signing_block: bytes = b""
    signing_block_offset: int = -1
    gaps: list[bytes] = field(default_factory=list)
    trailing_gap: bytes = b""
    extra_notes: list[str] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        return [entry.name for entry in self.entries]

    def entry(self, name: str) -> ZipEntry:
        for entry in self.entries:
            if entry.name == name:
                return entry
        raise EntryNotFound(f"APK 里没有条目：{name}")

    def material(self, name: str) -> _Material:
        for item in self.materials:
            if item.entry.name == name:
                return item
        raise EntryNotFound(f"APK 里没有条目：{name}")


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def _u16(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<H", raw, offset)[0]


def _u32(raw: bytes, offset: int) -> int:
    return struct.unpack_from("<I", raw, offset)[0]


def _find_eocd(raw: bytes) -> int:
    """从尾部找 EOCD（容忍注释；最多回退 64KB + 22）。"""
    start = max(0, len(raw) - (0xFFFF + 22))
    index = raw.rfind(EOCD_SIG, start)
    while index >= 0:
        if index + 22 <= len(raw):
            comment_len = _u16(raw, index + 20)
            if index + 22 + comment_len == len(raw):
                return index
        index = raw.rfind(EOCD_SIG, start, index)
    raise NotAnApkError("找不到 EOCD（不是 ZIP/APK，或文件被截断）")


def _find_signing_block(raw: bytes, cd_offset: int) -> tuple[bytes, int]:
    """定位 APK Signing Block（位于 Central Directory 之前，magic 结尾）。"""
    if cd_offset < 32:
        return b"", -1
    if raw[cd_offset - 16:cd_offset] != SIG_BLOCK_MAGIC:
        return b"", -1
    size2 = struct.unpack_from("<Q", raw, cd_offset - 24)[0]
    total = size2 + 8
    start = cd_offset - total
    if start < 0 or struct.unpack_from("<Q", raw, start)[0] != size2:
        return b"", -1
    return raw[start:cd_offset], start


def _parse_local(raw: bytes, offset: int, compress_size: int) -> tuple[bytes, bytes, bytes]:
    """读 local header → (name_bytes, extra, data)。"""
    if raw[offset:offset + 4] != LOCAL_SIG:
        raise NotAnApkError(f"local header 签名错误（偏移 {offset}）")
    name_len = _u16(raw, offset + 26)
    extra_len = _u16(raw, offset + 28)
    header_end = offset + 30 + name_len + extra_len
    name_bytes = raw[offset + 30:offset + 30 + name_len]
    extra = raw[offset + 30 + name_len:header_end]
    return name_bytes, extra, raw[header_end:header_end + compress_size]


def _parse_descriptor(raw: bytes, offset: int, flags: int) -> bytes:
    """若用了 data descriptor（bit 3），返回其原始字节。"""
    if not flags & 0x0008:
        return b""
    pos = offset
    if raw[pos:pos + 4] == b"PK\x07\x08":
        pos += 4
    pos += 12  # crc + csize + usize
    return raw[offset:pos]


def read_archive(path: str | Path) -> Archive:
    """完整解析一个 APK（保留重建所需的全部原始字节）。"""
    target = Path(path)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise ApkError(f"读不到文件：{exc}") from exc
    if len(raw) < 22:
        raise NotAnApkError("文件太小，不可能是 ZIP/APK")

    eocd = _find_eocd(raw)
    comment_len = _u16(raw, eocd + 20)
    comment = raw[eocd + 22:eocd + 22 + comment_len]
    total_entries = _u16(raw, eocd + 10)
    cd_size = _u32(raw, eocd + 12)
    cd_offset = _u32(raw, eocd + 16)
    notes: list[str] = []
    if raw[cd_offset - 4:cd_offset] == ZIP64_EOCD_SIG or cd_offset == 0xFFFFFFFF or total_entries == 0xFFFF:
        raise ApkError("不支持 ZIP64（>65535 条目或 >4GB）的 APK")

    signing_block, block_offset = _find_signing_block(raw, cd_offset)

    entries: list[ZipEntry] = []
    materials: list[_Material] = []
    gaps: list[bytes] = []
    expected_end = 0
    unordered = False
    cursor = cd_offset
    for _ in range(total_entries):
        if raw[cursor:cursor + 4] != CENTRAL_SIG:
            raise NotAnApkError(f"central directory 签名错误（偏移 {cursor}）")
        version_made_by = _u16(raw, cursor + 4)
        version_needed = _u16(raw, cursor + 6)
        flags = _u16(raw, cursor + 8)
        method = _u16(raw, cursor + 10)
        time_raw = _u16(raw, cursor + 12)
        date_raw = _u16(raw, cursor + 14)
        crc = _u32(raw, cursor + 16)
        compress_size = _u32(raw, cursor + 20)
        file_size = _u32(raw, cursor + 24)
        name_len = _u16(raw, cursor + 28)
        extra_len = _u16(raw, cursor + 30)
        comment_field_len = _u16(raw, cursor + 32)
        internal_attr = _u16(raw, cursor + 36)
        external_attr = _u32(raw, cursor + 38)
        header_offset = _u32(raw, cursor + 42)
        name_start = cursor + 46
        name_bytes = raw[name_start:name_start + name_len]
        cd_extra = raw[name_start + name_len:name_start + name_len + extra_len]
        cd_comment = raw[name_start + name_len + extra_len:
                        name_start + name_len + extra_len + comment_field_len]
        cursor = name_start + name_len + extra_len + comment_field_len

        if flags & 0x0001:
            raise ApkError(f"不支持加密条目：{name_bytes.decode('utf-8', 'replace')}")
        name = name_bytes.decode("utf-8", "replace")
        date_time = (
            (date_raw >> 9) + 1980,
            (date_raw >> 5) & 0x0F,
            date_raw & 0x1F,
            time_raw >> 11,
            (time_raw >> 5) & 0x3F,
            (time_raw & 0x1F) * 2,
        )
        local_name, local_extra, data = _parse_local(raw, header_offset, compress_size)
        descriptor = _parse_descriptor(raw, header_offset + 30 + len(local_name) + len(local_extra)
                                      + len(data), flags)
        local_len = 30 + len(local_name) + len(local_extra)

        # 记录「上一条结束 → 本条开始」之间的原始间隙（有些工具会插入对齐填充），
        # 重建时原样搬回去才能做到字节级无损。
        if header_offset >= expected_end:
            gaps.append(raw[expected_end:header_offset])
        else:
            unordered = True
            gaps.append(b"")
        expected_end = header_offset + local_len + len(data) + len(descriptor)

        entry = ZipEntry(
            name=name,
            file_size=file_size,
            compress_size=compress_size,
            method=method,
            crc=crc,
            date_time=date_time,
            header_offset=header_offset,
        )
        entries.append(entry)
        materials.append(_Material(
            entry=entry,
            name_bytes=name_bytes,
            local_extra=local_extra,
            data=data,
            descriptor=descriptor,
            version_made_by=version_made_by,
            version_needed=version_needed,
            flags=flags,
            internal_attr=internal_attr,
            external_attr=external_attr,
            cd_extra=cd_extra,
            cd_comment=cd_comment,
        ))

    if signing_block:
        notes.append(f"检测到 APK Signing Block（{len(signing_block)} 字节）")
    if any(item.descriptor for item in materials):
        notes.append("存在 data descriptor（重建时会关闭 bit 3 以兼容 Android 安装器）")
    if unordered:
        notes.append("条目在文件里不是按顺序排列的（重建会重排，无法字节级还原）")
    region_end = block_offset if signing_block else cd_offset
    trailing_gap = raw[expected_end:region_end] if 0 <= expected_end < region_end else b""
    if trailing_gap:
        notes.append(f"签名块/中央目录前有 {len(trailing_gap)} 字节原始填充")
    return Archive(
        path=target,
        raw=raw,
        entries=entries,
        materials=materials,
        comment=comment,
        cd_offset=cd_offset,
        cd_size=cd_size,
        signing_block=signing_block,
        signing_block_offset=block_offset,
        gaps=gaps,
        trailing_gap=trailing_gap,
        extra_notes=notes,
    )


def open_apk(path: str | Path) -> list[ZipEntry]:
    """打开 APK，返回条目列表（**保持原顺序**，含大小/方法/CRC/偏移）。"""
    return read_archive(path).entries


# ---------------------------------------------------------------------------
# 读取 / 解包
# ---------------------------------------------------------------------------
def read_entry(archive: Archive | str | Path, name: str) -> bytes:
    """读单个条目并解压成原始 bytes。"""
    source = archive if isinstance(archive, Archive) else read_archive(archive)
    material = source.material(name)
    return _inflate(material)


def _inflate(material: _Material) -> bytes:
    entry = material.entry
    if entry.method == METHOD_STORE:
        return material.data
    if entry.method != METHOD_DEFLATE:
        raise ApkError(f"不支持的压缩方法 {entry.method}（条目 {entry.name}）")
    try:
        return zlib.decompress(material.data, -15)
    except zlib.error as exc:
        raise ApkError(f"解压失败（条目 {entry.name}）：{exc}") from exc


def extract(archive: Archive | str | Path, name: str, out_dir: str | Path) -> dict[str, Any]:
    """解出一个条目到 ``out_dir``（按条目名保留相对路径），返回落盘信息。"""
    source = archive if isinstance(archive, Archive) else read_archive(archive)
    payload = read_entry(source, name)
    root = Path(out_dir)
    safe_parts = [part for part in str(name).replace("\\", "/").split("/") if part not in ("", ".", "..")]
    if not safe_parts:
        raise ApkError(f"条目名不安全：{name!r}")
    target = root.joinpath(*safe_parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return {"ok": True, "name": name, "path": str(target), "bytes": len(payload)}


# ---------------------------------------------------------------------------
# 重建
# ---------------------------------------------------------------------------
def _needs_store(name: str) -> bool:
    """这些文件必须 STORE（不压缩）：.so 需要页对齐且 Android 直接从 APK mmap 加载。"""
    return name.lower().endswith(_SO_SUFFIXES)


def _align_extra(offset: int, name_len: int, page: int) -> bytes:
    """算出让数据起始偏移对齐到 page 的 extra field（zipalign 同款 id 0xd935）。"""
    base = offset + 30 + name_len
    need = (-base) % page
    if need < 4:
        need += page
    payload = b"\x00" * (need - 4)
    return struct.pack("<HH", ALIGN_EXTRA_ID, need - 4) + payload


def _build_local(
    *,
    name_bytes: bytes,
    extra: bytes,
    flags: int,
    method: int,
    version_needed: int,
    date_time: Sequence[int],
    crc: int,
    compress_size: int,
    file_size: int,
) -> bytes:
    year, month, day, hour, minute, second = list(date_time)[:6]
    date_raw = ((int(year) - 1980) << 9) | (int(month) << 5) | int(day)
    time_raw = (int(hour) << 11) | (int(minute) << 5) | (int(second) // 2)
    header = struct.pack(
        "<4sHHHHHIIIHH",
        LOCAL_SIG,
        version_needed,
        flags,
        method,
        time_raw,
        date_raw,
        crc,
        compress_size,
        file_size,
        len(name_bytes),
        len(extra),
    )
    return header + name_bytes + extra


def _build_central(
    *,
    name_bytes: bytes,
    extra: bytes,
    comment: bytes,
    flags: int,
    method: int,
    version_made_by: int,
    version_needed: int,
    date_time: Sequence[int],
    crc: int,
    compress_size: int,
    file_size: int,
    internal_attr: int,
    external_attr: int,
    header_offset: int,
) -> bytes:
    year, month, day, hour, minute, second = list(date_time)[:6]
    date_raw = ((int(year) - 1980) << 9) | (int(month) << 5) | int(day)
    time_raw = (int(hour) << 11) | (int(minute) << 5) | (int(second) // 2)
    header = struct.pack(
        "<4sHHHHHHIIIHHHHHII",
        CENTRAL_SIG,
        version_made_by,
        version_needed,
        flags,
        method,
        time_raw,
        date_raw,
        crc,
        compress_size,
        file_size,
        len(name_bytes),
        len(extra),
        len(comment),
        0,
        internal_attr,
        external_attr,
        header_offset,
    )
    return header + name_bytes + extra + comment


@dataclass(slots=True)
class _Planned:
    """重建计划中的一条条目。"""

    name: str
    name_bytes: bytes
    data: bytes
    method: int
    crc: int
    file_size: int
    date_time: tuple[int, int, int, int, int, int]
    flags: int
    version_made_by: int
    version_needed: int
    internal_attr: int
    external_attr: int
    local_extra: bytes
    cd_extra: bytes
    cd_comment: bytes
    alignment: int
    reuse_from: _Material | None
    gap_before: bytes = b""
    orig_offset: int = -1
    orig_end: int = -1


def _plan(
    archive: Archive,
    changes: Mapping[str, bytes | str],
    *,
    strip_sig: bool,
    align: bool,
    page: int,
    deflate_level: int,
    allow_new: bool = True,
) -> tuple[list[_Planned], list[str], list[str], list[str]]:
    """生成重建计划：返回 (计划列表, 变更名, 移除名, 新增名)。"""
    changed: list[str] = []
    removed: list[str] = []
    plan: list[_Planned] = []
    for index, material in enumerate(archive.materials):
        entry = material.entry
        gap = archive.gaps[index] if index < len(archive.gaps) else b""
        local_len = 30 + len(material.name_bytes) + len(material.local_extra)
        orig_end = entry.header_offset + local_len + len(material.data) + len(material.descriptor)
        if strip_sig and is_signature_entry(entry.name):
            removed.append(entry.name)
            continue
        if entry.name in changes:
            payload = changes[entry.name]
            if isinstance(payload, str):
                payload = payload.encode("utf-8")
            if not isinstance(payload, (bytes, bytearray)):
                raise ApkError(f"变更内容必须是 bytes/str：{entry.name}")
            payload = bytes(payload)
            stored = _needs_store(entry.name)
            method, data = _compress(payload, store=stored, level=deflate_level)
            plan.append(_Planned(
                name=entry.name,
                name_bytes=material.name_bytes,
                data=data,
                method=method,
                crc=zlib.crc32(payload) & 0xFFFFFFFF,
                file_size=len(payload),
                date_time=entry.date_time,
                flags=material.flags & ~0x0008,
                version_made_by=material.version_made_by,
                version_needed=max(material.version_needed, 45 if stored else 20),
                internal_attr=material.internal_attr,
                external_attr=material.external_attr,
                local_extra=b"",
                cd_extra=material.cd_extra,
                cd_comment=material.cd_comment,
                alignment=page if (align and stored) else 0,
                reuse_from=None,
                gap_before=b"",
            ))
            changed.append(entry.name)
            continue
        # 未变更：原样搬运
        stored = entry.method == METHOD_STORE
        plan.append(_Planned(
            name=entry.name,
            name_bytes=material.name_bytes,
            data=material.data,
            method=entry.method,
            crc=entry.crc,
            file_size=entry.file_size,
            date_time=entry.date_time,
            flags=material.flags & ~0x0008,
            version_made_by=material.version_made_by,
            version_needed=material.version_needed,
            internal_attr=material.internal_attr,
            external_attr=material.external_attr,
            local_extra=material.local_extra,
            cd_extra=material.cd_extra,
            cd_comment=material.cd_comment,
            alignment=page if (align and stored) else 0,
            reuse_from=material,
            gap_before=gap,
            orig_offset=entry.header_offset,
            orig_end=orig_end,
        ))

    planned_names = {item.name for item in plan}
    new_names = sorted(set(changes) - planned_names)
    if new_names and not allow_new:
        raise EntryNotFound(f"要替换的条目不存在：{'、'.join(new_names[:5])}（allow_new=False）")
    added: list[str] = []
    for name in new_names:
        payload = changes[name]
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, (bytes, bytearray)):
            raise ApkError(f"新增内容必须是 bytes/str：{name}")
        payload = bytes(payload)
        name_bytes = name.encode("utf-8")
        stored = _needs_store(name)
        method, data = _compress(payload, store=stored, level=deflate_level)
        plan.append(_Planned(
            name=name,
            name_bytes=name_bytes,
            data=data,
            method=method,
            crc=zlib.crc32(payload) & 0xFFFFFFFF,
            file_size=len(payload),
            date_time=(1980, 1, 1, 0, 0, 0),   # 新增条目用 ZIP 纪元，保证确定性
            flags=0,
            version_made_by=20,
            version_needed=45 if stored else 20,
            internal_attr=0,
            external_attr=0o100644 << 16,
            local_extra=b"",
            cd_extra=b"",
            cd_comment=b"",
            alignment=page if (align and stored) else 0,
            reuse_from=None,
            gap_before=b"",
        ))
        added.append(name)
    return plan, changed, removed, added


def _compress(payload: bytes, *, store: bool, level: int) -> tuple[int, bytes]:
    if store:
        return METHOD_STORE, payload
    compressor = zlib.compressobj(level, zlib.DEFLATED, -15)
    data = compressor.compress(payload) + compressor.flush()
    return METHOD_DEFLATE, data


def replace(
    src: str | Path,
    out_path: str | Path,
    changes: Mapping[str, bytes | str] | None = None,
    *,
    strip_sig: bool = True,
    align: bool = True,
    page: int = DEFAULT_PAGE_SIZE,
    deflate_level: int = DEFLATE_LEVEL,
    allow_new: bool = True,
) -> dict[str, Any]:
    """重建 APK：替换/新增条目的内容，可选去旧签名与对齐，写到 ``out_path``。

    - 未变更条目的压缩字节与 local header 原样搬运（不重新压缩，速度快且 CRC 稳定）；
    - ``changes`` 里**不存在于原 APK 的名字会被追加为新条目**（按名字排序，日期用 ZIP 纪元）；
    - ``strip_sig=True`` 删除 v1 签名条目与 APK Signing Block；
    - ``align=True`` 把 STORE 条目（.so 等）的数据起始偏移对齐到 ``page``；
    - 无变更 + ``strip_sig=False`` + ``align=False`` 时输出与原文件**逐字节一致**。
    """
    archive = read_archive(src)
    plan, changed, removed, added = _plan(
        archive,
        dict(changes or {}),
        strip_sig=strip_sig,
        align=align,
        page=max(4, int(page)),
        deflate_level=deflate_level,
        allow_new=allow_new,
    )

    buffer = io.BytesIO()
    directory = bytearray()
    offset = 0
    faithful = True
    for item in plan:
        # 原始间隙只在「此前每条都与原文件逐字节相同」时搬回去，否则布局已经变了。
        gap = b""
        if item.reuse_from is None:
            faithful = False
        elif faithful:
            if item.orig_offset == offset:
                gap = item.gap_before
            else:
                faithful = False
        if gap:
            buffer.write(gap)
            offset += len(gap)

        extra = item.local_extra
        padded = False
        if item.alignment:
            current = offset + 30 + len(item.name_bytes) + len(extra)
            if current % item.alignment != 0:
                extra = _align_extra(offset, len(item.name_bytes), item.alignment)
                padded = True
        local = _build_local(
            name_bytes=item.name_bytes,
            extra=extra,
            flags=item.flags,
            method=item.method,
            version_needed=item.version_needed,
            date_time=item.date_time,
            crc=item.crc,
            compress_size=len(item.data),
            file_size=item.file_size,
        )
        buffer.write(local)
        buffer.write(item.data)
        written_end = offset + len(local) + len(item.data)
        if faithful and (padded or written_end != item.orig_end):
            faithful = False
        directory += _build_central(
            name_bytes=item.name_bytes,
            extra=item.cd_extra,
            comment=item.cd_comment,
            flags=item.flags,
            method=item.method,
            version_made_by=item.version_made_by,
            version_needed=item.version_needed,
            date_time=item.date_time,
            crc=item.crc,
            compress_size=len(item.data),
            file_size=item.file_size,
            internal_attr=item.internal_attr,
            external_attr=item.external_attr,
            header_offset=offset,
        )
        offset = written_end

    if faithful:
        # 末尾填充也原样搬回（签名块/中央目录前的那段），保证字节级一致
        buffer.write(archive.trailing_gap)

    body = buffer.getvalue()
    keep_block = bool(archive.signing_block) and not strip_sig
    block = archive.signing_block if keep_block else b""
    cd_offset = len(body) + len(block)
    payload = body + block + bytes(directory) + struct.pack(
        "<4sHHHHIIH",
        EOCD_SIG,
        0,
        0,
        len(plan),
        len(plan),
        len(directory),
        cd_offset,
        len(archive.comment),
    ) + archive.comment

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)

    identical = payload == archive.raw
    return {
        "out": str(target),
        "bytes": len(payload),
        "entries": len(plan),
        "changed": changed,
        "added": added,
        "removed": removed,
        "kept_signing_block": keep_block,
        "aligned_page": page if align else 0,
        "identical": identical,
        "notes": list(archive.extra_notes) + (
            ["保留了旧 Signing Block：内容已变更，签名必然失效，请重新签名"] if keep_block and (changed or removed) else []
        ),
    }


def entry_crc_map(archive: Archive | str | Path) -> dict[str, str]:
    """条目名 → CRC32（十六进制），用于重建前后的完整性比对。"""
    source = archive if isinstance(archive, Archive) else read_archive(archive)
    return {entry.name: f"{entry.crc:08x}" for entry in source.entries}


def compare_archives(left: str | Path, right: str | Path) -> dict[str, Any]:
    """逐条目比对两个 APK（新增/缺失/内容变化的条目名）。"""
    a = read_archive(left)
    b = read_archive(right)
    names_a = {entry.name: entry for entry in a.entries}
    names_b = {entry.name: entry for entry in b.entries}
    added = sorted(set(names_b) - set(names_a))
    removed = sorted(set(names_a) - set(names_b))
    changed = sorted(
        name for name in set(names_a) & set(names_b)
        if names_a[name].crc != names_b[name].crc or names_a[name].file_size != names_b[name].file_size
    )
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "same": not added and not removed and not changed,
        "left_entries": len(a.entries),
        "right_entries": len(b.entries),
    }
