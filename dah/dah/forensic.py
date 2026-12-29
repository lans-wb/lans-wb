"""DAH 取证/解码内核（decode v1）：编码识别、多层解码、二进制取证、归档检查与技巧库。

设计边界（见 data/decode_v1_contract.md 第 1-2 节）：

- 纯标准库、零网络、零云调用、确定性（同输入同输出，不掺时间/随机）；
- **不执行被分析内容**：不 import/run/eval 样本，不反编译；
- **不做密码爆破/破解**：加密归档只报 ``encrypted=True``，不尝试解密；
- 所有公共函数都不向调用方抛异常，失败降级为 ``{"ok": False, "error": ..., "note": ...}``
  或空列表；输入有上限（MAX_INPUT / MAX_DECODE_DEPTH / PREVIEW / 各类遍历上限）。

``analyze``/``bin_info`` 中关于“加壳/格式”的判断都是**启发式线索**，不是确定结论。
"""

from __future__ import annotations

import base64
import bz2
import gzip
import hashlib
import html
import io
import json
import lzma
import math
import quopri
import re
import struct
import sys
import tarfile
import tempfile
import time
import unicodedata
import urllib.parse
import zipfile
import zlib
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import paths

__all__ = [
    "MAX_INPUT",
    "MAX_DECODE_DEPTH",
    "PREVIEW",
    "CODECS",
    "TECHNIQUES",
    "sniff",
    "shannon",
    "block_entropy",
    "printable_ratio",
    "guess_text_encoding",
    "analyze_bytes",
    "detect_path",
    "decode_once",
    "score_text",
    "decode_auto",
    "caesar_bruteforce",
    "xor_bruteforce",
    "xor_with_key",
    "extract_strings",
    "hash_identify",
    "hash_compute",
    "archive_info",
    "archive_extract",
    "bin_info",
    "pyc_info",
    "png_info",
    "pdf_info",
    "jwt_decode",
    "match_techniques",
    "seed_techniques",
    "analyze",
    "main",
]

MAX_INPUT = 32 * 1024 * 1024      # 单文件读取上限
MAX_DECODE_DEPTH = 6              # 自动多层解码深度上限
PREVIEW = 600                     # 文本预览上限（字符）
MAX_MEMBERS = 2000                # 归档成员数上限
MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024
MAX_RATIO = 200                   # 压缩比上限（防 zip bomb）

#: 24 个 codec（契约冻结顺序）。
CODECS: tuple[str, ...] = (
    "base64",
    "base64url",
    "base32",
    "base85",
    "hex",
    "hexdump",
    "url",
    "html",
    "rot13",
    "atbash",
    "caesar",
    "morse",
    "binary",
    "octal",
    "unicode_escape",
    "quoted_printable",
    "jwt",
    "a1z26",
    "punycode",
    "gzip",
    "zlib",
    "bz2",
    "lzma",
    "reverse",
)

#: 各 kind 的元信息：中文说明、扩展名、group、is_archive、is_compressed、is_executable、is_text。
_KIND_META: dict[str, tuple[str, str, str, bool, bool, bool, bool]] = {
    "zip": ("Zip 压缩包", ".zip", "archive", True, True, False, False),
    "gzip": ("GZip 压缩数据", ".gz", "compressed", False, True, False, False),
    "bz2": ("BZip2 压缩数据", ".bz2", "compressed", False, True, False, False),
    "xz": ("XZ/LZMA 压缩数据", ".xz", "compressed", False, True, False, False),
    "7z": ("7-Zip 压缩包", ".7z", "archive", True, True, False, False),
    "rar": ("RAR 压缩包", ".rar", "archive", True, True, False, False),
    "tar": ("POSIX Tar 归档", ".tar", "archive", True, False, False, False),
    "pe": ("Windows PE 可执行文件", ".exe", "executable", False, False, True, False),
    "elf": ("ELF 可执行文件", "", "executable", False, False, True, False),
    "macho": ("Mach-O 可执行文件", "", "executable", False, False, True, False),
    "zip-doc": ("Office OpenXML 文档（Zip 容器）", ".docx", "document", True, True, False, False),
    "pdf": ("PDF 文档", ".pdf", "document", False, False, False, False),
    "png": ("PNG 图片", ".png", "image", False, False, False, False),
    "jpg": ("JPEG 图片", ".jpg", "image", False, False, False, False),
    "gif": ("GIF 图片", ".gif", "image", False, False, False, False),
    "bmp": ("BMP 图片", ".bmp", "image", False, False, False, False),
    "webp": ("WebP 图片", ".webp", "image", False, False, False, False),
    "sqlite": ("SQLite 数据库", ".sqlite", "data", False, False, False, False),
    "pyc": ("Python 字节码", ".pyc", "data", False, False, False, False),
    "class": ("Java Class 字节码", ".class", "data", False, False, False, False),
    "java": ("Java 源码", ".java", "text", False, False, False, True),
    "ps1": ("PowerShell 脚本", ".ps1", "text", False, False, False, True),
    "json": ("JSON 文本", ".json", "text", False, False, False, True),
    "xml": ("XML 文本", ".xml", "text", False, False, False, True),
    "text": ("纯文本", ".txt", "text", False, False, False, True),
    "utf16-text": ("UTF-16 文本", ".txt", "text", False, False, False, True),
    "unknown": ("未知格式", "", "unknown", False, False, False, False),
}

#: Python 字节码 magic（整数，小端）→ 版本。3.12 由当前解释器动态补充。
_PYC_MAGIC: dict[int, str] = {
    62211: "2.7",
    3394: "3.7",
    3413: "3.8",
    3425: "3.9",
    3439: "3.10",
    3495: "3.11",
    3531: "3.12",
    3571: "3.13",
    3600: "3.14",
}

#: PE machine → （arch, bits）。
_PE_MACHINE: dict[int, tuple[str, int]] = {
    0x014C: ("i386", 32),
    0x8664: ("x86-64", 64),
    0x01C0: ("arm", 32),
    0x01C4: ("arm", 32),
    0xAA64: ("arm64", 64),
    0x0200: ("ia64", 64),
}

#: ELF machine → arch。
_ELF_MACHINE: dict[int, str] = {
    3: "i386",
    62: "x86-64",
    40: "arm",
    183: "arm64",
    243: "riscv",
    8: "mips",
    21: "ppc64",
    22: "s390x",
}

#: Mach-O cputype → arch。
_MACHO_CPU: dict[int, str] = {
    7: "i386",
    0x01000007: "x86-64",
    12: "arm",
    0x0100000C: "arm64",
    18: "powerpc",
}

#: 归档压缩比/大小可疑阈值（用于 archive_info 的 suspicious）。
_SUSPICIOUS_RATIO = MAX_RATIO
_NESTED_SUFFIXES: dict[str, str] = {
    ".tar.gz": "tar.gz",
    ".tar.bz2": "tar.bz2",
    ".tar.xz": "tar.xz",
    ".zip": "zip",
    ".tgz": "tar.gz",
    ".tbz2": "tar.bz2",
    ".txz": "tar.xz",
    ".gz": "gzip",
    ".bz2": "bz2",
    ".xz": "xz",
    ".tar": "tar",
    ".7z": "7z",
    ".rar": "rar",
}


# ---------------------------------------------------------------------------
# 基础工具（全部内部兜底，不抛）
# ---------------------------------------------------------------------------


def _fail(error: Any = "", note: str = "", **extra: Any) -> dict[str, Any]:
    """统一失败结构：ok=False + 可读 error/note。"""

    if isinstance(error, BaseException):
        message = f"{type(error).__name__}: {error}"
    else:
        message = str(error or "unknown-error")
    payload: dict[str, Any] = {"ok": False, "error": message, "note": str(note or "")}
    payload.update(extra)
    return payload


def _as_bytes(data: Any) -> bytes:
    """尽力把输入转 bytes（bytes/bytearray/memoryview/str），失败返回 b""。"""

    if isinstance(data, bytes):
        return data
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8", errors="replace")
    return b""


def _text_ratio(text: str) -> float:
    """字符串可打印比例（含空白），用于判断“像文本”。"""

    if not text:
        return 0.0
    printable = sum(1 for ch in text if ch in "\n\r\t" or ch.isprintable())
    return printable / len(text)


def _control_ratio(text: str) -> float:
    """不可打印控制字符比例（换行/回车/制表不算控制）。"""

    if not text:
        return 1.0
    bad = sum(1 for ch in text if ord(ch) < 32 and ch not in "\n\r\t")
    return bad / len(text)


def _bytes_to_text(payload: bytes) -> str:
    """bytes → 尽量可读的 str：UTF-8 可读就用 UTF-8，否则 latin-1 保证可逆。"""

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("latin-1", errors="replace")
    if _text_ratio(text) >= 0.85:
        return text
    return payload.decode("latin-1", errors="replace")


def _hex_preview(payload: bytes, limit: int = 1200) -> str:
    """bytes 的十六进制预览（截断，附长度说明位置由调用方 note 负责）。"""

    raw = payload[: max(0, limit)] if limit else b""
    suffix = "…" if len(payload) > len(raw) else ""
    return raw.hex() + suffix


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_limited(path: str | Path) -> tuple[bytes, str]:
    """流式读文件，最多 MAX_INPUT 字节；返回 (data, note)。"""

    target = Path(path)
    size = target.stat().st_size
    with target.open("rb") as handle:
        data = handle.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        return data[:MAX_INPUT], f"文件超过上限，仅读取前 {MAX_INPUT} 字节（原 {size} 字节）"
    return data, ""


def _iso_from_unix(ts: int) -> str:
    """Unix 时间戳 → ISO UTC 文本；0/非法返回空串。"""

    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))
    except (OverflowError, OSError, ValueError):
        return ""


# ---------------------------------------------------------------------------
# 文本/熵统计
# ---------------------------------------------------------------------------


def shannon(data: bytes) -> float:
    """香农熵（0-8 bit/byte）；空输入为 0.0。"""

    try:
        payload = _as_bytes(data)
        if not payload:
            return 0.0
        counts = [0] * 256
        for byte in payload:
            counts[byte] += 1
        total = len(payload)
        entropy = 0.0
        for count in counts:
            if count:
                p = count / total
                entropy -= p * math.log2(p)
        return round(entropy, 4)
    except Exception:  # noqa: BLE001 - 契约要求不抛
        return 0.0


def block_entropy(data: bytes, block: int = 4096) -> dict[str, Any]:
    """分块熵统计：返回 mean/max/min/blocks/high_blocks（>7.2）。"""

    try:
        payload = _as_bytes(data)
        size = max(1, int(block or 4096))
        chunks = [payload[index:index + size] for index in range(0, len(payload), size)]
        values = [shannon(chunk) for chunk in chunks]
        mean = round(sum(values) / len(values), 4) if values else 0.0
        maximum = round(max(values), 4) if values else 0.0
        minimum = round(min(values), 4) if values else 0.0
        return {
            "ok": True,
            "block": size,
            "blocks": len(values),
            "mean": mean,
            "max": maximum,
            "min": minimum,
            "high_blocks": sum(1 for value in values if value > 7.2),
            "entropies": values,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def printable_ratio(data: bytes) -> float:
    """ASCII 可打印字节比例（32-126 与 \\t\\n\\r）；空输入 0.0。"""

    try:
        payload = _as_bytes(data)
        if not payload:
            return 0.0
        printable = sum(1 for byte in payload if 32 <= byte <= 126 or byte in (9, 10, 13))
        return round(printable / len(payload), 4)
    except Exception:  # noqa: BLE001
        return 0.0


def _looks_utf16_text(data: bytes) -> str:
    """UTF-16 文本启发式：返回 "utf-16-le"/"utf-16-be"/""。"""

    if len(data) < 4 or len(data) % 2:
        return ""
    for order, high_index in (("utf-16-le", 1), ("utf-16-be", 0)):
        pairs = len(data) // 2
        zeros = 0
        for index in range(pairs):
            if data[index * 2 + high_index] == 0:
                zeros += 1
        if zeros / pairs < 0.6:
            continue
        try:
            text = data.decode(order)
        except UnicodeDecodeError:
            continue
        if _text_ratio(text) >= 0.9:
            return order
    return ""


def guess_text_encoding(data: bytes) -> str:
    """猜测文本编码：ascii/utf-8/utf-8-bom/utf-16-le/utf-16-be/latin-1/binary。"""

    try:
        payload = _as_bytes(data)
        if not payload:
            return "binary"
        if payload.startswith(b"\xef\xbb\xbf"):
            return "utf-8-bom"
        if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
            return "utf-16-le" if payload.startswith(b"\xff\xfe") else "utf-16-be"
        if all(byte < 128 for byte in payload):
            control = sum(1 for byte in payload if byte < 32 and byte not in (9, 10, 13))
            if control / len(payload) < 0.05:
                return "ascii"
        utf16 = _looks_utf16_text(payload)
        if utf16:
            return utf16
        try:
            text = payload.decode("utf-8")
            if _text_ratio(text) >= 0.9 and sum(1 for ch in text if ord(ch) < 32 and ch not in "\n\r\t") / max(1, len(text)) < 0.05:
                return "utf-8"
        except UnicodeDecodeError:
            pass
        try:
            payload.decode("latin-1")
            if printable_ratio(payload) >= 0.85:
                return "latin-1"
        except UnicodeDecodeError:
            pass
        return "binary"
    except Exception:  # noqa: BLE001
        return "binary"


# ---------------------------------------------------------------------------
# sniff / analyze_bytes / detect_path
# ---------------------------------------------------------------------------


def _sniff(kind: str, *, confidence: str = "high", note: str = "", name: str = "") -> dict[str, Any]:
    """按 kind 生成 sniff 返回结构（所有 bool 字段齐全）。"""

    desc, ext, group, is_archive, is_compressed, is_executable, is_text = _KIND_META.get(
        kind, _KIND_META["unknown"]
    )
    if name and not ext:
        suffix = Path(name).suffix.lower()
        if suffix:
            ext = suffix
    return {
        "ok": True,
        "kind": kind,
        "desc": desc,
        "ext": ext,
        "group": group,
        "is_archive": is_archive,
        "is_compressed": is_compressed,
        "is_executable": is_executable,
        "is_text": is_text,
        "confidence": confidence,
        "note": note,
    }


def _zip_doc_kind(data: bytes) -> str:
    """Zip 容器内识别 docx/xlsx/pptx；否则返回空串。"""

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
        if "word/document.xml" in names or any(name.startswith("word/") for name in names):
            return "docx"
        if "xl/workbook.xml" in names or any(name.startswith("xl/") for name in names):
            return "xlsx"
        if "ppt/presentation.xml" in names or any(name.startswith("ppt/") for name in names):
            return "pptx"
    except Exception:  # noqa: BLE001 - 坏 zip 仍可按 magic 识别
        return ""
    return ""


def sniff(data: bytes, name: str = "") -> dict[str, Any]:
    """按魔数/结构识别格式；返回 kind/group/is_* 等结构，永不抛异常。"""

    try:
        payload = _as_bytes(data)
        lower_name = str(name or "").lower()
        size = len(payload)

        if not payload:
            return _sniff("unknown", confidence="low", note="空输入", name=name)

        # 压缩/归档 -------------------------------------------------------
        if payload.startswith(b"PK\x03\x04") or payload.startswith(b"PK\x05\x06") or payload.startswith(b"PK\x07\x08"):
            doc_kind = _zip_doc_kind(payload)
            if doc_kind or lower_name.endswith((".docx", ".xlsx", ".pptx")):
                extension = {"docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx"}.get(doc_kind, ".docx")
                result = _sniff("zip-doc", confidence="high", note=f"Zip 容器，文档类型={doc_kind or '未知'}", name=name)
                result["ext"] = extension
                return result
            return _sniff("zip", confidence="high", name=name)
        if payload.startswith(b"\x1f\x8b"):
            return _sniff("gzip", confidence="high", name=name)
        if payload.startswith(b"BZh"):
            return _sniff("bz2", confidence="high", name=name)
        if payload.startswith(b"\xfd7zXZ\x00"):
            return _sniff("xz", confidence="high", name=name)
        if payload.startswith(b"7z\xbc\xaf\x27\x1c"):
            return _sniff("7z", confidence="high", name=name)
        if payload.startswith(b"Rar!\x1a\x07"):
            return _sniff("rar", confidence="high", name=name)
        if size >= 262 and payload[257:262] in (b"ustar", b"ustar"):
            return _sniff("tar", confidence="high", name=name)

        # 可执行 ----------------------------------------------------------
        if payload[:2] == b"MZ" and size >= 0x40:
            e_lfanew = struct.unpack_from("<I", payload, 0x3C)[0] if size >= 0x40 else 0
            if 0 <= e_lfanew <= size - 4 and payload[e_lfanew:e_lfanew + 4] == b"PE\x00\x00":
                return _sniff("pe", confidence="high", name=name)
            return _sniff("pe", confidence="low", note="MZ 头但未找到 PE 签名", name=name)
        if payload.startswith(b"\x7fELF"):
            return _sniff("elf", confidence="high", name=name)
        if payload[:4] in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                           b"\xcf\xfa\xed\xfe"):
            return _sniff("macho", confidence="high", name=name)
        if payload.startswith(b"\xca\xfe\xba\xbe") and size >= 8:
            # CAFEBABE：Java class 与 Mach-O fat 共用；minor 合理时按 Java class。
            minor = struct.unpack_from(">H", payload, 4)[0]
            if minor < 0x0100:
                return _sniff("class", confidence="high", name=name)
            return _sniff("macho", confidence="medium", name=name)

        # 文档/图片/数据库 ------------------------------------------------
        if payload.startswith(b"%PDF-"):
            return _sniff("pdf", confidence="high", name=name)
        if payload.startswith(b"\x89PNG\r\n\x1a\n"):
            return _sniff("png", confidence="high", name=name)
        if payload.startswith(b"\xff\xd8\xff"):
            return _sniff("jpg", confidence="high", name=name)
        if payload.startswith((b"GIF87a", b"GIF89a")):
            return _sniff("gif", confidence="high", name=name)
        if payload.startswith(b"BM") and size >= 14:
            return _sniff("bmp", confidence="medium", name=name)
        if payload[:4] == b"RIFF" and size >= 12 and payload[8:12] == b"WEBP":
            return _sniff("webp", confidence="high", name=name)
        if payload.startswith(b"SQLite format 3\x00"):
            return _sniff("sqlite", confidence="high", name=name)

        # Python 字节码：magic 前两字节 + \r\n，且 magic 在已知表/当前解释器。
        if size >= 16 and payload[2:4] == b"\r\n":
            magic_int = int.from_bytes(payload[:4], "little")
            if magic_int in _PYC_MAGIC or magic_int == _current_pyc_magic():
                return _sniff("pyc", confidence="high", name=name)

        # 文本类 ----------------------------------------------------------
        encoding = guess_text_encoding(payload)
        is_utf16 = encoding.startswith("utf-16")
        if is_utf16:
            try:
                text = payload.decode(encoding)
            except UnicodeDecodeError:
                text = payload.decode("utf-8", errors="replace")
            return _sniff("utf16-text", confidence="medium", note=f"编码启发式={encoding}", name=name)
        if encoding in ("ascii", "utf-8", "utf-8-bom", "latin-1"):
            try:
                text = payload.decode("utf-8-sig" if encoding == "utf-8-bom" else ("utf-8" if encoding != "latin-1" else "latin-1"))
            except UnicodeDecodeError:
                text = payload.decode("utf-8", errors="replace")
            stripped = text.strip()
            if stripped.startswith(("{", "[")):
                try:
                    json.loads(stripped)
                    return _sniff("json", confidence="high", name=name)
                except json.JSONDecodeError:
                    pass
            if stripped.startswith("<?xml") or (stripped.startswith("<") and "</" in stripped):
                return _sniff("xml", confidence="medium", name=name)
            if lower_name.endswith(".java") or (
                re.search(r"(?m)^\s*(public|private|protected)\s+(final\s+)?class\s+\w+", text)
                and ("public " in text or "import java" in text or "System.out" in text)
            ):
                return _sniff("java", confidence="medium", name=name)
            if lower_name.endswith(".ps1") or re.search(
                r"(?m)^\s*(param\s*\(|\$env:|Write-Output|function\s+[A-Za-z_]\w*)", text
            ):
                return _sniff("ps1", confidence="medium", name=name)
            if _text_ratio(text) >= 0.9:
                return _sniff("text", confidence="medium", note=f"编码启发式={encoding}", name=name)
        if size >= 16 and payload[2:4] == b"\r\n" and payload[0:2] <= b"\x99\x99":
            return _sniff("pyc", confidence="low", note="疑似 Python 字节码（magic 未知）", name=name)
        return _sniff("unknown", confidence="low", note="未命中已知魔数", name=name)
    except Exception as exc:  # noqa: BLE001 - sniff 本身也不能抛
        return _fail(exc, note="格式识别内部错误")


def _current_pyc_magic() -> int:
    """当前解释器的 pyc magic 整数（导入失败返回 0）。"""

    try:
        import importlib.util

        return int.from_bytes(importlib.util.MAGIC_NUMBER[:4], "little")
    except Exception:  # noqa: BLE001
        return 0


def _embedded_signatures(data: bytes) -> list[tuple[str, int]]:
    """找内嵌的已知魔数偏移（用于 findings），按偏移排序。"""

    signatures = (
        (b"PK\x03\x04", "zip"),
        (b"\x1f\x8b", "gzip"),
        (b"%PDF-", "pdf"),
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"\x7fELF", "elf"),
    )
    found: list[tuple[str, int]] = []
    for magic, label in signatures:
        start = 1
        while True:
            index = data.find(magic, start)
            if index < 0:
                break
            found.append((label, index))
            start = index + 1
            if len(found) > 32:
                return found
    found.sort(key=lambda item: item[1])
    return found


def _base_analysis(data: bytes, name: str = "") -> dict[str, Any]:
    """analyze_bytes 的共用主体（sniff + 统计 + findings + techniques + next）。"""

    payload = _as_bytes(data)
    info = sniff(payload, name)
    if not info.get("ok", False):
        return info
    entropy = shannon(payload)
    blocks = block_entropy(payload)
    printable = printable_ratio(payload)
    encoding = guess_text_encoding(payload)
    findings: list[dict[str, str]] = []
    kind = str(info.get("kind") or "unknown")
    if entropy > 7.2 and len(payload) >= 64:
        findings.append({"signal": "high-entropy", "note": f"熵={entropy} 偏高，接近加密/压缩/加壳数据"})
    if entropy < 2.0 and len(payload) >= 64:
        findings.append({"signal": "low-entropy", "note": f"熵={entropy} 偏低，可能存在重复填充或明文结构"})
    if info.get("is_text") and printable > 0.85:
        findings.append({"signal": "text-like", "note": f"可打印比例={printable}，可能是可直接阅读文本"})
    for embedded_kind, offset in _embedded_signatures(payload):
        if offset > 0:
            findings.append({"signal": f"embedded-{embedded_kind}", "note": f"偏移 {offset} 处发现 {embedded_kind} 魔数（疑似拼接/尾随数据）"})
    if b"UPX!" in payload:
        findings.append({"signal": "upx-marker", "note": "发现 UPX! 标记（可能 UPX 加壳）"})
    if b"PK\x03\x04" in payload and kind not in ("zip", "zip-doc"):
        findings.append({"signal": "zip-appended", "note": "非 Zip 文件内含 Zip 局部头（疑似附加压缩包）"})
    signals = [kind] + [item["signal"] for item in findings]
    matched = match_techniques(signals)
    techniques = [item["id"] for item in matched[:8]]
    next_steps = _next_steps(kind, findings, techniques)
    result = dict(info)
    result.update({
        "size": len(payload),
        "entropy": entropy,
        "entropy_blocks": {key: blocks.get(key) for key in ("mean", "max", "high_blocks", "blocks")},
        "printable_ratio": printable,
        "encoding": encoding,
        "sha256": _sha256(payload),
        "findings": findings,
        "techniques": techniques,
        "next": next_steps,
    })
    return result


def analyze_bytes(data: bytes, name: str = "") -> dict[str, Any]:
    """字节级分析：格式 + 熵/可打印比/编码 + 哈希 + 线索/技巧/下一步。"""

    try:
        payload = _as_bytes(data)
        note = ""
        if len(payload) > MAX_INPUT:
            payload = payload[:MAX_INPUT]
            note = f"输入超过 {MAX_INPUT} 字节，仅分析前 {MAX_INPUT} 字节"
        result = _base_analysis(payload, name)
        if not result.get("ok", False):
            return result
        if note:
            result["note"] = "；".join(part for part in (result.get("note", ""), note) if part)
        return result
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def detect_path(path: str | Path) -> dict[str, Any]:
    """读盘并分析文件（单文件上限 MAX_INPUT）；不存在/非文件返回 ok=False。"""

    try:
        target = Path(path)
        if not target.is_file():
            return _fail(f"not-found: {path!s}", note="文件不存在或不是普通文件", path=str(target), name=target.name)
        data, note = _read_limited(target)
        result = analyze_bytes(data, target.name)
        result["path"] = str(target)
        result["name"] = target.name
        if note:
            result["note"] = "；".join(part for part in (result.get("note", ""), note) if part)
        return result
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, path=str(path), name=Path(str(path)).name)


def _next_steps(kind: str, findings: Iterable[dict[str, str]], techniques: Sequence[str]) -> list[str]:
    """按识别结果给出确定性的中文下一步建议（不是自动执行）。"""

    steps: list[str] = []
    signals = {item.get("signal", "") for item in findings}
    if kind in ("base64", "hex", "text", "unknown") or "high-entropy" in signals:
        steps.append("用 `decode auto`（decode_auto）尝试多层解码；若失败再看熵与文件头")
    if kind in ("zip", "zip-doc", "tar", "gzip", "bz2", "xz", "7z", "rar"):
        steps.append("用 `archive` 子命令列出成员；加密包只报 encrypted，不做密码爆破")
    if kind in ("pe", "elf", "macho"):
        steps.append("用 `bin` 子命令看节表/导入/overlay；加壳判断仅为启发式")
    if kind == "pyc":
        steps.append("用 `pyc` 子命令读版本/mtime；不反编译，反编译需另用合法工具")
    if kind == "png":
        steps.append("用 `png` 子命令看 chunks/文本块/尾随数据")
    if kind == "pdf":
        steps.append("用 `pdf` 子命令看对象数/Encrypt/JS/EmbeddedFile")
    if "embedded-zip" in signals or "zip-appended" in signals:
        steps.append("检查尾随/内嵌数据：可提取偏移后的字节再 detect")
    if not steps:
        steps.append("先用 `detect` 确认格式，再按 `decode`/`strings`/`hash` 顺序取证")
    if techniques:
        steps.append(f"参考技巧库：{', '.join(techniques[:3])}（seed 后可用 `decode technique` 查询）")
    return steps[:4]


# ===========================================================================
# Codec 层：24 个编码/压缩解码器
# ===========================================================================


def _b64pad(text: str) -> str:
    """补齐 base64 的 '=' padding（按 4 的倍数）。"""

    return text + "=" * ((-len(text)) % 4)


def _inflate_zlib(raw: bytes, wbits: int) -> bytes:
    """带输出上限的 zlib/gzip 解压（防解压炸弹；超过上限抛 ValueError）。"""

    engine = zlib.decompressobj(wbits)
    output = engine.decompress(raw, MAX_TOTAL_UNCOMPRESSED + 1)
    output += engine.flush()
    if len(output) > MAX_TOTAL_UNCOMPRESSED:
        raise ValueError(f"解压结果超过上限 {MAX_TOTAL_UNCOMPRESSED} 字节")
    return output


def _caesar_text(text: str, shift: int) -> str:
    """凯撒位移（解码方向：字母码减 shift）；非字母原样。"""

    shift = int(shift) % 26
    out: list[str] = []
    for char in text:
        code = ord(char)
        if 65 <= code <= 90:
            out.append(chr((code - 65 - shift) % 26 + 65))
        elif 97 <= code <= 122:
            out.append(chr((code - 97 - shift) % 26 + 97))
        else:
            out.append(char)
    return "".join(out)


_ATBASH_TABLE = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "ZYXWVUTSRQPONMLKJIHGFEDCBAzyxwvutsrqponmlkjihgfedcba",
)

_MORSE: dict[str, str] = {
    ".-": "A", "-...": "B", "-.-.": "C", "-..": "D", ".": "E", "..-.": "F",
    "--.": "G", "....": "H", "..": "I", ".---": "J", "-.-": "K", ".-..": "L",
    "--": "M", "-.": "N", "---": "O", ".--.": "P", "--.-": "Q", ".-.": "R",
    "...": "S", "-": "T", "..-": "U", "...-": "V", ".--": "W", "-..-": "X",
    "-.--": "Y", "--..": "Z", "-----": "0", ".----": "1", "..---": "2",
    "...--": "3", "....-": "4", ".....": "5", "-....": "6", "--...": "7",
    "---..": "8", "----.": "9", ".-.-.-": ".", "--..--": ",", "..--..": "?",
    "-..-.": "/", "-....-": "-", "-.--.": "(", "-.--.-": ")", ".----.": "'",
    ".-..-.": '"', "---...": ":", "-.-.-.": ";", "..--.-": "_", ".-.-.": "+",
    "...-..-": "$", ".--.-.": "@", "": " ",
}


def _decode_payload(text: str, codec: str) -> tuple[bool, str, bytes, str, str]:
    """内部统一解码：返回 (ok, 文本, payload_bytes, note, error)。

    二进制 codec 的 ``文本`` 用可逆的 latin-1 表示，便于 ``decode_auto`` 继续递归。
    """

    try:
        if isinstance(text, bytes):
            raw = text.decode("latin-1", errors="replace")
        else:
            raw = str(text or "")
        name = str(codec or "").strip().lower()
        payload: bytes = b""
        note = ""

        if name == "base64":
            clean = re.sub(r"\s+", "", raw)
            if clean.startswith("data:"):
                clean = clean.split(",", 1)[-1]
            if not clean:
                return False, "", b"", "", "空输入"
            payload = base64.b64decode(_b64pad(clean), validate=False)
            if not payload and clean:
                return False, "", b"", "", "base64 解码结果为空"
            note = "已按标准 base64 解码（自动补 padding）"
        elif name == "base64url":
            clean = re.sub(r"\s+", "", raw).replace("-", "+").replace("_", "/")
            if not clean:
                return False, "", b"", "", "空输入"
            payload = base64.b64decode(_b64pad(clean), validate=False)
            note = "已按 base64url 解码（-/_ 还原为 +//）"
        elif name == "base32":
            clean = re.sub(r"\s+", "", raw).upper().rstrip("=")
            if not clean:
                return False, "", b"", "", "空输入"
            clean += "=" * ((-len(clean)) % 8)
            payload = base64.b32decode(clean, casefold=True)
            note = "已按 base32 解码"
        elif name == "base85":
            clean = re.sub(r"\s+", "", raw)
            if not clean:
                return False, "", b"", "", "空输入"
            try:
                payload = base64.b85decode(clean)
                note = "已按 base85（RFC 1924）解码"
            except Exception:  # noqa: BLE001
                payload = base64.a85decode(clean.replace("<~", "").replace("~>", ""))
                note = "已按 Ascii85（Adobe）解码"
        elif name == "hex":
            clean = re.sub(r"(?i)0x", "", raw)
            clean = re.sub(r"[\s,;:_-]+", "", clean)
            if not clean:
                return False, "", b"", "", "空输入"
            if len(clean) % 2:
                return False, "", b"", "", "十六进制长度为奇数，无法按字节解码"
            payload = bytes.fromhex(clean)
            note = "已按十六进制解码"
        elif name == "hexdump":
            out = bytearray()
            for line in raw.splitlines():
                body = line
                match = re.match(r"^\s*(?:0x)?[0-9A-Fa-f]{4,16}\s{2,}", line)
                if match:
                    body = line[match.end():]
                body = body.split("|", 1)[0]
                for token in re.findall(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{2}(?![0-9A-Fa-f])", body):
                    out.append(int(token, 16))
            if not out:
                # 纯 hex 文本兜底
                clean = re.sub(r"[\s,;:_-]+", "", raw)
                if clean and len(clean) % 2 == 0:
                    out.extend(bytes.fromhex(clean))
            if not out:
                return False, "", b"", "", "未找到 hexdump 数据"
            payload = bytes(out)
            note = "已按 hexdump 行格式回读"
        elif name == "url":
            if not raw:
                return False, "", b"", "", "空输入"
            decoded = urllib.parse.unquote_plus(raw)
            decoded = re.sub(
                r"%u([0-9A-Fa-f]{4})",
                lambda match: chr(int(match.group(1), 16)),
                decoded,
            )
            payload = decoded.encode("utf-8", errors="replace")
            note = "已按 URL 百分号编码解码（含 %uXXXX 兜底）"
        elif name == "html":
            decoded = html.unescape(raw)
            payload = decoded.encode("utf-8", errors="replace")
            note = "已解码 HTML 实体"
        elif name == "rot13":
            decoded = _caesar_text(raw, 13)
            payload = decoded.encode("utf-8", errors="replace")
            note = "ROT13（凯撒 shift=13）"
        elif name in ("caesar", "caesar:13") or name.startswith("caesar:"):
            try:
                shift = int(name.split(":", 1)[1]) if ":" in name else 13
            except ValueError:
                shift = 13
            decoded = _caesar_text(raw, shift)
            payload = decoded.encode("utf-8", errors="replace")
            note = f"凯撒位移解码 shift={shift}"
        elif name == "atbash":
            decoded = raw.translate(_ATBASH_TABLE)
            payload = decoded.encode("utf-8", errors="replace")
            note = "Atbash 字母镜像解码"
        elif name == "morse":
            working = raw.replace("−", "-").replace("–", "-").replace("·", ".").replace("•", ".")
            word_sep = re.split(r"\s*[/|]\s*", working) if re.search(r"[/|]", working) else [working]
            words: list[str] = []
            for part in word_sep:
                tokens = re.split(r"\s{2,}", part.strip()) if re.search(r"\s{2,}", part.strip()) else [part.strip()]
                letters: list[str] = []
                for token in tokens:
                    codes = token.split()
                    if not codes:
                        continue
                    letters.append("".join(_MORSE.get(code, "?") for code in codes))
                words.append("".join(letters) if " " not in "".join(words) else "".join(letters))
            # 上面的分支保留：单空格时按字母分隔；双空格/斜杠时作为词边界
            if len(word_sep) == 1 and re.search(r"\s{2,}", working):
                words = ["".join(_MORSE.get(code, "?") for code in token.split()) for token in re.split(r"\s{2,}", working.strip())]
            decoded = " ".join(words).strip()
            if not decoded or set(decoded) == {"?"}:
                return False, "", b"", "", "摩斯码没有可识别符号（支持 . - / | 与双空格）"
            payload = decoded.encode("utf-8", errors="replace")
            note = "摩斯码解码（/、|、双空格均可作词分隔）"
        elif name == "binary":
            bits = re.sub(r"[^01]", "", raw)
            if not bits or len(bits) % 8:
                return False, "", b"", "", "二进制串为空或长度不是 8 的倍数"
            payload = bytes(int(bits[index:index + 8], 2) for index in range(0, len(bits), 8))
            note = "按 8 位二进制解码"
        elif name == "octal":
            tokens = re.findall(r"0o[0-7]+|[0-7]{1,3}", raw)
            if not tokens:
                return False, "", b"", "", "未找到八进制字节"
            values: list[int] = []
            for token in tokens:
                value = int(token[2:] if token.startswith("0o") else token, 8)
                if value > 255:
                    return False, "", b"", "", f"八进制值超出字节范围：{token}"
                values.append(value)
            payload = bytes(values)
            note = "按八进制字节解码"
        elif name == "unicode_escape":
            pattern = re.compile(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|x[0-9A-Fa-f]{2}|[nrtbfv0\\'\"ab])")

            def _replace(match: re.Match[str]) -> str:
                token = match.group(1)
                if token.startswith("u"):
                    return chr(int(token[1:], 16))
                if token.startswith("U"):
                    try:
                        return chr(int(token[1:], 16))
                    except (ValueError, OverflowError):
                        return match.group(0)
                if token.startswith("x"):
                    return chr(int(token[1:], 16))
                return {
                    "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
                    "v": "\v", "0": "\0", "\\": "\\", "'": "'", '"': '"',
                    "a": "\a",
                }.get(token, token)

            decoded = pattern.sub(_replace, raw)
            payload = decoded.encode("utf-8", errors="replace")
            note = "已解码 unicode/反斜杠转义"
        elif name == "quoted_printable":
            if not raw:
                return False, "", b"", "", "空输入"
            decoded = quopri.decodestring(raw.encode("utf-8", errors="replace")).decode("utf-8", errors="replace")
            payload = decoded.encode("utf-8", errors="replace")
            note = "已按 quoted-printable 解码"
        elif name == "jwt":
            info = jwt_decode(raw)
            if not info.get("ok", False):
                return False, "", b"", "", info.get("error", "JWT 解析失败")
            decoded = json.dumps({"header": info["header"], "payload": info["payload"]}, ensure_ascii=False)
            payload = decoded.encode("utf-8", errors="replace")
            note = f"JWT 解析（只解码不校验签名，alg={info.get('alg', '')}）"
        elif name == "a1z26":
            # 结构校验：只允许数字与分隔符（- / | 逗号分号），避免从二进制垃圾里捡数字。
            if not re.fullmatch(r"[\d\s,，;；/|\\-]+", raw) or not re.search(r"\d", raw):
                return False, "", b"", "", "A1Z26 输入不是纯数字序列"
            word_parts = re.split(r"\s*[/|]\s*", raw.strip()) if re.search(r"[/|]", raw) else [raw]
            words: list[str] = []
            for part in word_parts:
                tokens = [int(item) for item in re.findall(r"\d+", part)]
                if not tokens or any(value < 1 or value > 26 for value in tokens):
                    return False, "", b"", "", "A1Z26 需要 1-26 的数字序列"
                words.append("".join(chr(ord("A") + value - 1) for value in tokens))
            decoded = " ".join(word for word in words if word)
            payload = decoded.encode("utf-8", errors="replace")
            note = "按 A1Z26（1=A…26=Z）解码（/、| 作词分隔）"
        elif name == "punycode":
            labels = raw.split(".")
            changed = False
            decoded_labels: list[str] = []
            for label in labels:
                if label.lower().startswith("xn--"):
                    try:
                        decoded_labels.append(label[4:].encode("ascii").decode("punycode"))
                        changed = True
                        continue
                    except Exception:  # noqa: BLE001
                        decoded_labels.append(label)
                else:
                    decoded_labels.append(label)
            decoded = ".".join(decoded_labels)
            if not changed:
                return False, decoded, b"", "没有 xn-- 标签，原样返回", "未找到 punycode 标签"
            payload = decoded.encode("utf-8", errors="replace")
            note = "已解码 punycode 标签"
        elif name == "gzip":
            source = raw.encode("latin-1", errors="replace")
            payload = _inflate_zlib(source, 16 + zlib.MAX_WBITS)
            note = f"gzip 解压得到 {len(payload)} 字节（二进制预览见 bytes）"
        elif name == "zlib":
            source = raw.encode("latin-1", errors="replace")
            payload = _inflate_zlib(source, zlib.MAX_WBITS)
            note = f"zlib 解压得到 {len(payload)} 字节（二进制预览见 bytes）"
        elif name == "bz2":
            source = raw.encode("latin-1", errors="replace")
            engine = bz2.BZ2Decompressor()
            payload = engine.decompress(source, max_length=MAX_TOTAL_UNCOMPRESSED + 1)
            if len(payload) > MAX_TOTAL_UNCOMPRESSED:
                raise ValueError(f"解压结果超过上限 {MAX_TOTAL_UNCOMPRESSED} 字节")
            note = f"bzip2 解压得到 {len(payload)} 字节（二进制预览见 bytes）"
        elif name == "lzma":
            source = raw.encode("latin-1", errors="replace")
            engine = lzma.LZMADecompressor()
            payload = engine.decompress(source, max_length=MAX_TOTAL_UNCOMPRESSED + 1)
            if len(payload) > MAX_TOTAL_UNCOMPRESSED:
                raise ValueError(f"解压结果超过上限 {MAX_TOTAL_UNCOMPRESSED} 字节")
            note = f"lzma/xz 解压得到 {len(payload)} 字节（二进制预览见 bytes）"
        elif name == "reverse":
            decoded = raw[::-1]
            payload = decoded.encode("utf-8", errors="replace")
            note = "字符串反转"
        else:
            return False, "", b"", "", f"未知 codec：{codec!r}（支持 {', '.join(CODECS)}）"

        if name in ("gzip", "zlib", "bz2", "lzma"):
            decoded = _bytes_to_text(payload)
        else:
            decoded = _bytes_to_text(payload) if payload else ""
            if name in ("url", "html", "rot13", "atbash", "caesar", "morse", "binary",
                        "octal", "unicode_escape", "quoted_printable", "a1z26", "reverse",
                        "punycode", "jwt", "hex", "hexdump"):
                try:
                    decoded = payload.decode("utf-8")
                except UnicodeDecodeError:
                    decoded = payload.decode("utf-8", errors="replace")
        return True, decoded, payload, note, ""
    except Exception as exc:  # noqa: BLE001 - codec 失败统一降级
        return False, "", b"", "", f"{type(exc).__name__}: {exc}"


def decode_once(text: str, codec: str) -> dict[str, Any]:
    """用指定 codec 解码一次；返回 ``{"ok","codec","text","bytes","note"}``。"""

    name = str(codec or "").strip().lower()
    try:
        ok, decoded, payload, note, error = _decode_payload(text, name)
    except Exception as exc:  # noqa: BLE001
        ok, decoded, payload, note, error = False, "", b"", "", f"{type(exc).__name__}: {exc}"
    if not ok:
        reason = error or "解码失败"
        return {
            "ok": False,
            "codec": name,
            "text": "",
            "bytes": "",
            "note": f"{reason}；原始输入 {len(str(text))} 字符",
            "error": reason,
        }
    return {
        "ok": True,
        "codec": name,
        "text": decoded,
        "bytes": _hex_preview(payload),
        "note": note,
    }


def score_text(text: str) -> int:
    """可读文本打分（0-100）：可打印比例 + 字母/中文/常见词加分 - 控制字符惩罚。"""

    try:
        value = str(text or "")
        if not value:
            return 0
        printable = sum(1 for char in value if char in "\n\r\t" or char.isprintable())
        ratio = printable / len(value)
        score = ratio * 58.0
        useful = sum(
            1
            for char in value
            if char.isalnum() or char in " \n\r\t.,;:!?-_/()[]{}<>'\"=+%&@#$*"
        )
        score += (useful / len(value)) * 18.0
        alnum = sum(1 for char in value if char.isalnum() or char in " \n\r\t") / len(value)
        if alnum < 0.6:
            # 符号/乱码占比过高时不应仅因可打印就得高分（如 @@@$$$%%%、? ?）。
            score -= (0.6 - alnum) * 120.0
        latin_noise = sum(1 for char in value if 0x80 <= ord(char) <= 0x024F)
        if latin_noise:
            # Latin-1/扩展区随机字节同样“isprintable()”，但不是可读文本。
            score -= (latin_noise / len(value)) * 80.0
        control = sum(1 for char in value if ord(char) < 32 and char not in "\n\r\t")
        score -= min(35.0, (control / len(value)) * 120.0)
        if "\ufffd" in value:
            score -= 20.0
        # ⚠️ 转义/百分号编码形态：这类"可打印"并不是自然文本，必须让位给解出来的明文。
        # 否则实测会出现「编码形式反而比明文分高」的倒挂：
        #   "%E4%BD%A0%E5%A5%BD%E4%B8%96%E7%95%8C"=88  >  "你好世界"=84
        #   "\x32\x30\x32\x36..."=84  ==  "20261122"=84（严格大于判据永不成立）
        # 结果就是中文百分号编码、数字的 \xNN/\NNN 转义全都解不出来。
        escape_hits = 0
        escape_hits += len(re.findall(r"%[0-9A-Fa-f]{2}", value))
        escape_hits += len(re.findall(r"\\x[0-9A-Fa-f]{2}", value))
        escape_hits += len(re.findall(r"\\[0-7]{3}", value))
        if escape_hits:
            density = escape_hits / max(1.0, len(value) / 3.0)
            score -= min(45.0, density * 34.0)
        if ratio >= 0.97:
            score += 8.0
        lowered = value.lower()
        for token in (
            "flag{", " the ", " and ", "http", "def ", "import ", "class ",
            "return", "error", "module", "missing", "not ", "from ", "select ",
            "hello", "world", "test", "data", "file", "user", "admin", "password",
            "的", "是", "了", "在", "和", "错误", "文件", "数据", "结果",
        ):
            if token in lowered:
                score += 3.0
        if len(value) >= 20:
            score += 4.0
        if len(value) < 8 and value.isupper() and value.isalpha() and " " not in value:
            # 短全大写字母（如 a1z26 伪造的 ICFFB）不足以证明“恢复成功”。
            score -= 28.0
        if _control_ratio(value) > 0.25:
            score -= 15.0
        return max(0, min(100, int(round(score))))
    except Exception:  # noqa: BLE001
        return 0


def _looks_encoded(text: str) -> bool:
    """启发式判断输入“看起来像编码/压缩数据”，避免把 base64 误当可读文本。"""

    stripped = text.strip()
    if not stripped:
        return False
    if re.fullmatch(r"[A-Za-z0-9+/=_-]{12,}", stripped) and len(stripped) % 4 in (0, 2, 3):
        return True
    if re.fullmatch(r"[0-9A-Fa-f]{16,}", stripped) and len(stripped) % 2 == 0:
        return True
    if re.fullmatch(r"[A-Z2-7=]{16,}", stripped.upper()):
        return True
    if re.fullmatch(r"[01\s]{16,}", stripped) and len(re.sub(r"\s", "", stripped)) % 8 == 0:
        return True
    if re.fullmatch(r"[.\-/\s|]{12,}", stripped) and ("." in stripped or "-" in stripped):
        return True
    if re.fullmatch(r"[\d\s,\-]{12,}", stripped) and all(
        1 <= int(token) <= 26 for token in re.findall(r"\d+", stripped)
    ):
        return True
    if "%" in stripped and re.search(r"%[0-9A-Fa-f]{2}", stripped):
        return True
    if "&" in stripped and re.search(r"&[A-Za-z]+;", stripped):
        return True
    if "\\u" in stripped or "\\x" in stripped:
        return True
    # 八进制字节转义（如 \344\275\240）：可打印但不是可读文本，曾漏判导致
    # 自动解码直接"认为原文已可读"而放弃（中文/数字的八进制转义全解不出来）。
    if len(re.findall(r"\\[0-7]{3}", stripped)) >= 2:
        return True
    if stripped.count(".") == 2 and re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", stripped):
        return True
    return False


#: 字母置换类 codec：会把 `\x32` 改成 `\c32`/`\k32` 这种"躲开结构标记"的写法，
#: 对带转义标记的输入它们只会制造伪候选，绝不能参与（见 decode_auto 的护栏）。
_LETTER_TRANSFORMS = frozenset({"atbash", "rot13", "reverse", "caesar", "a1z26"})


def _has_escape_markers(text: str) -> bool:
    """输入是否含转义/百分号/引号可打印编码标记。"""

    if not text:
        return False
    if re.search(r"%[0-9A-Fa-f]{2}", text):          # percent-encoding
        return True
    if re.search(r"\\x[0-9A-Fa-f]{2}", text):         # \xNN
        return True
    if re.search(r"\\u[0-9A-Fa-f]{4}", text):         # \uNNNN
        return True
    if re.search(r"\\[0-7]{3}", text):                # \NNN 八进制
        return True
    return bool(re.search(r"=[0-9A-Fa-f]{2}", text))  # quoted-printable =XX


def _structural_codecs(text: str) -> set[str]:
    """根据输入形态判断哪些 codec 算“结构性解码”（可优先作为自动链候选）。"""

    structural = {"gzip", "zlib", "bz2", "lzma"}
    stripped = text.strip()
    if re.fullmatch(r"[A-Za-z0-9+/=_-]{8,}", stripped):
        structural.update({"base64", "base64url", "base32", "base85"})
    if re.fullmatch(r"[0-9A-Fa-f\s:-]{8,}", stripped):
        structural.add("hex")
    if "%" in stripped:
        structural.add("url")
    if re.search(r"&[A-Za-z]+;", stripped):
        structural.add("html")
    if "\\u" in stripped or "\\x" in stripped:
        structural.add("unicode_escape")
    if "=" in stripped:
        structural.add("quoted_printable")
    if re.fullmatch(r"[01\s]+", stripped) and re.sub(r"\s", "", stripped):
        structural.add("binary")
    if re.fullmatch(r"[0-7\s]+", stripped):
        structural.add("octal")
    if re.fullmatch(r"[.\-/\s|]+", stripped) and ("." in stripped or "-" in stripped):
        structural.add("morse")
    if re.fullmatch(r"[\d\s,\-]+", stripped) and stripped:
        structural.add("a1z26")
    if stripped.lower().startswith("xn--") or ".xn--" in stripped.lower():
        structural.add("punycode")
    if stripped.count(".") == 2:
        structural.add("jwt")
    if "000000" in stripped[:32] or re.search(r"(?m)^\s*[0-9A-Fa-f]{8}\s{2,}", stripped):
        structural.add("hexdump")
    return structural


def decode_auto(text: str, *, max_depth: int = MAX_DECODE_DEPTH) -> dict[str, Any]:
    """自动多层解码：候选打分 → 递归 → score_text 选最优链。

    返回 ``{"ok","chain","text","score","bytes_len","layer_scores","stop","tried","note"}``。
    """

    try:
        if isinstance(text, bytes):
            source = text.decode("latin-1", errors="replace")
        else:
            source = str(text or "")
        depth = max(0, min(int(max_depth), 8))
        initial_score = score_text(source)
        best_score = initial_score
        best_text = source
        best_chain: list[str] = []
        best_scores = [initial_score]
        states: list[tuple[str, list[str], list[int]]] = [(source, [], [initial_score])]
        tried: set[str] = set()
        seen: set[str] = {source}
        stop_reason = "no-candidate"
        no_candidates = False

        for _level in range(depth):
            textual: list[tuple[int, str, list[str], list[int], bool]] = []
            exploratory: list[tuple[int, str, list[str], list[int], bool]] = []
            for current, chain, scores in states:
                # 每层都用“当前 blob”重算结构候选集，不能沿用原始输入的判断。
                current_structural = _structural_codecs(current)
                escape_marked = _has_escape_markers(current)
                for codec in CODECS:
                    if escape_marked and codec in _LETTER_TRANSFORMS:
                        # 字母置换会把 \x32 变成 \c32（把结构标记"洗掉"），从而骗过
                        # 转义惩罚拿到更高分 —— 实测这会让自动解码反而选错 atbash 链。
                        continue
                    ok, decoded, _payload, _note, _error = _decode_payload(current, codec)
                    if not ok or not decoded or decoded == current:
                        continue
                    if decoded in seen:
                        continue
                    seen.add(decoded)
                    tried.add(codec)
                    candidate_score = score_text(decoded)
                    candidate = (
                        candidate_score,
                        decoded,
                        chain + [codec],
                        scores + [candidate_score],
                        codec in current_structural,
                    )
                    if _text_ratio(decoded) >= 0.9 and _control_ratio(decoded) <= 0.05 and candidate_score >= 40:
                        textual.append(candidate)
                    else:
                        exploratory.append(candidate)
            if not textual and not exploratory:
                no_candidates = True
                stop_reason = "no-candidate"
                break
            textual.sort(key=lambda item: (-item[0], len(item[2]), item[2]))
            exploratory.sort(
                key=lambda item: (
                    0 if item[4] else 1,
                    -item[0],
                    len(item[2]),
                    item[2],
                )
            )
            states = [(item[1], item[2], item[3]) for item in textual[:6] + exploratory[:6]]
            eligible: list[tuple[int, str, list[str], list[int], bool]] = []
            for item in textual:
                candidate_score, candidate_text, candidate_chain, candidate_scores, structural_hit = item
                if candidate_score < 60 or _looks_encoded(candidate_text):
                    continue
                if _looks_encoded(best_text):
                    # 当前最优仍是“编码态”时，允许结构性解码把分数略降的可读文本翻出来
                    # （如 base64(gzip(text))：flag 文本 87 分 < 外层 base64 88 分）。
                    if structural_hit or candidate_score > best_score:
                        eligible.append(item)
                else:
                    if candidate_score > best_score or (structural_hit and candidate_score >= best_score):
                        eligible.append(item)
            if eligible:
                eligible.sort(key=lambda item: (-item[0], len(item[2]), item[2]))
                top_score, top_text, top_chain, top_scores, _structural = eligible[0]
                best_score, best_text, best_chain, best_scores = top_score, top_text, top_chain, top_scores
            stop_reason = "depth-limit"
            if best_score >= 60 and not _looks_encoded(best_text) and _control_ratio(best_text) <= 0.1:
                stop_reason = "text-ok"
                break

        ok = best_score >= 60 and _control_ratio(best_text) <= 0.1
        if not ok:
            stop_reason = "no-candidate" if no_candidates and not tried else "low-score"
        final_text = best_text[:PREVIEW]
        if best_chain:
            note = "多层解码链：" + " → ".join(best_chain) + f"；最终打分 {best_score}"
        elif ok:
            note = "原文已是可读文本，无需解码"
        else:
            note = f"未找到可读结果（最高分 {best_score}）；可尝试手动指定 codec 或 XOR/凯撒爆破"
        if not _looks_encoded(source) and not best_chain and not ok:
            note += "；输入看起来不像编码数据"
        return {
            "ok": ok,
            "chain": list(best_chain),
            "text": final_text,
            "score": int(best_score),
            "bytes_len": len(best_text.encode("utf-8", errors="replace")),
            "layer_scores": [int(value) for value in best_scores],
            "stop": stop_reason,
            "tried": sorted(tried),
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(
            exc,
            chain=[],
            text="",
            score=0,
            bytes_len=0,
            layer_scores=[],
            stop="no-candidate",
            tried=[],
        )


def caesar_bruteforce(text: str, top: int = 3) -> list[dict[str, Any]]:
    """25 个凯撒位移候选，按 score_text 降序、shift 升序取 top。"""

    try:
        value = str(text or "")
        candidates = [
            {"shift": shift, "text": _caesar_text(value, shift), "score": score_text(_caesar_text(value, shift))}
            for shift in range(1, 26)
        ]
        candidates.sort(key=lambda item: (-item["score"], item["shift"]))
        return candidates[: max(1, int(top))]
    except Exception:  # noqa: BLE001
        return []


def xor_bruteforce(data: bytes, top: int = 5) -> dict[str, Any]:
    """单字节 XOR 0..255 全扫，按 score_text 排序取 top。"""

    try:
        payload = _as_bytes(data)
        note = ""
        if not payload:
            return {"ok": True, "candidates": [], "note": "空输入"}
        if len(payload) > 256 * 1024:
            payload = payload[:64 * 1024]
            note = "输入超过 256KB，仅取前 64KB 爆破"
        candidates: list[dict[str, Any]] = []
        for key in range(256):
            decoded = bytes(byte ^ key for byte in payload)
            text = _bytes_to_text(decoded)
            score = score_text(text)
            printable = printable_ratio(decoded)
            candidates.append({
                "key": key,
                "hex": f"0x{key:02x}",
                "score": score,
                "preview": text[:80].replace("\r", "\\r").replace("\n", "\\n"),
                "printable": printable,
            })
        candidates.sort(key=lambda item: (-item["score"], item["key"]))
        return {"ok": True, "candidates": candidates[: max(1, int(top))], "note": note}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, candidates=[])


def xor_with_key(data: bytes, key: bytes) -> dict[str, Any]:
    """用给定 key 重复 XOR 解码。"""

    try:
        payload = _as_bytes(data)
        key_bytes = _as_bytes(key)
        if not key_bytes:
            return _fail("empty-key", note="key 不能为空")
        decoded = bytes(byte ^ key_bytes[index % len(key_bytes)] for index, byte in enumerate(payload))
        text = _bytes_to_text(decoded)
        return {
            "ok": True,
            "key": key_bytes.hex(),
            "text": text[:PREVIEW],
            "bytes": _hex_preview(decoded),
            "printable": printable_ratio(decoded),
            "note": "",
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


#: "像文本的字符"白名单：ASCII 可打印 + 常见宽字符区（CJK/假名/谚文/全角/西里尔/阿拉伯/希伯来/拉丁扩展）
#:
#: 为什么必须白名单而不是"非控制字符都算"（第 33 轮实测）：UTF-16LE 里 BMP 有 6 万多码位，
#: 随机两字节有很高比例能落到"可打印"上，用"非控制"当判据会让 4KB 随机数据刷出几十条假串。
#: 用具体文本区段当判据，随机数据几乎不可能连续命中（实测见 tests/test_decode_strings.py）。
_TEXT_RANGES: tuple[tuple[int, int], ...] = (
    (0x00C0, 0x024F),  # 拉丁扩展
    (0x0400, 0x04FF),  # 西里尔
    (0x0590, 0x05FF),  # 希伯来
    (0x0600, 0x06FF),  # 阿拉伯
    (0x3000, 0x303F),  # CJK 标点
    (0x3040, 0x30FF),  # 假名
    (0x3400, 0x4DBF),  # CJK 扩展 A
    (0x4E00, 0x9FFF),  # CJK 基本区
    (0xAC00, 0xD7AF),  # 谚文
    (0xFF00, 0xFFEF),  # 全角/半角
)


def is_text_char(char: str) -> bool:
    """这个字符算"串里的字符"吗（不含控制符/私用区/代理区）。"""
    code = ord(char)
    if 0x20 <= code <= 0x7E:
        return True
    return any(low <= code <= high for low, high in _TEXT_RANGES)


def _scan_ascii_only(payload: bytes, minimum: int) -> list[dict[str, Any]]:
    """经典 ASCII 扫描（只认 0x20~0x7E 的连续字节）。

    `mode=ascii` 专用：字符级扫描会把 `中文HELLO` 合成一段（编码判为 utf-8），
    纯 ASCII 段落就被"吞"进混排里了。显式要 ascii 时，必须能单独拿到 `HELLO`。
    """
    results: list[dict[str, Any]] = []
    index = 0
    size = len(payload)
    while index < size:
        if 0x20 <= payload[index] <= 0x7E:
            start = index
            while index < size and 0x20 <= payload[index] <= 0x7E:
                index += 1
            if index - start >= minimum:
                results.append({
                    "offset": start,
                    "text": payload[start:index].decode("ascii", "replace")[:400],
                    "encoding": "ascii",
                })
        else:
            index += 1
    return results


def _scan_utf8_text(payload: bytes, minimum: int) -> list[dict[str, Any]]:
    """按 **UTF-8 字符**扫（ASCII 是它的子集）：中文等多字节串不会被切成碎片。

    噪声约束：随机二进制里单个双字节序列命中 UTF-8 的概率约 1/64，短串很容易"看起来像文本"。
    所以混排段（ASCII + 宽字符）**必须含至少 2 个连续宽字符**才算数——
    真实中文/俄文/阿拉伯文天然满足；随机数据几乎不可能连续命中（实测见 §37）。
    纯 ASCII 段不受这条约束，保持与旧行为一致。
    """
    results: list[dict[str, Any]] = []
    index = 0
    size = len(payload)
    while index < size:
        start = index
        chars: list[str] = []
        wide_run = 0       # 当前连续宽字符数
        wide_best = 0      # 本段最长连续宽字符数
        while index < size:
            byte = payload[index]
            if 0x20 <= byte <= 0x7E:
                chars.append(chr(byte))
                wide_run = 0
                index += 1
                continue
            length = 0
            if 0xC2 <= byte <= 0xDF:
                length = 2
            elif 0xE0 <= byte <= 0xEF:
                length = 3
            elif 0xF0 <= byte <= 0xF4:
                length = 4
            if not length or index + length > size:
                break
            try:
                char = payload[index:index + length].decode("utf-8")
            except UnicodeDecodeError:
                break
            if len(char) != 1 or not is_text_char(char):
                break
            chars.append(char)
            wide_run += 1
            wide_best = max(wide_best, wide_run)
            index += length
        if len(chars) >= minimum and (wide_best == 0 or wide_best >= 2):
            text = "".join(chars)[:400]
            encoding = "ascii" if all(ord(item) < 128 for item in chars) else "utf-8"
            results.append({"offset": start, "text": text, "encoding": encoding})
        if index == start:  # 没前进就手动跳过这个字节，避免死循环
            index += 1
    return results


#: CJK 家族区段：同一段文本里可以自然混排（中文+英文+数字+全角标点+假名）
_CJK_FAMILY = frozenset({"ascii", "cjk", "cjk-ext-a", "cjk-punct", "kana", "hangul", "fullwidth"})


def _blocks_coherent(blocks: set[str]) -> bool:
    """这段 UTF-16 宽字符文本"像人写的"吗。

    两条放行路径（第 33 轮实测校准）：
    - **同区段**：整段都是同一种文字（纯西里尔/纯希伯来…）；
    - **CJK 家族混排**：中文 + 英文 + 数字 + 全角标点 + 假名在真实文本里天然混在一起
      （「确认，继续。」「HELLO 中文 mixed」），一开始要求"同区段"会把这两类真实串全漏掉。
    随机二进制几乎不可能同时满足（噪声实测见 §37）。
    """
    if len(blocks) == 1:
        return True
    return blocks <= _CJK_FAMILY


def _scan_utf16le_text(payload: bytes, minimum: int, *, wide: bool) -> list[dict[str, Any]]:
    """扫 UTF-16LE。

    `wide=False`（默认 `both` 模式）：只认 `A\\x00B\\x00` 这种**高字节为 0** 的形态——
    噪声极低，且与旧行为一致。
    `wide=True`（显式 `mode=utf16`）：额外认中文这类宽字符。必须配三条结构约束，
    否则随机二进制会刷屏（第 33 轮实测：不加约束时 64KB 随机数据能吐出 300+ 条假 CJK 串）：
      1. **按 2 字节对齐**（offset 必须是偶数）——否则纯 ASCII 串的偏移 1 会被错读成 CJK；
      2. 整段**属于同一个字符区段**（全 CJK / 全谚文 / 全全角…），混合区段一律不认；
      3. 宽字符段至少 `max(minimum, 4)` 个字符。
    即便如此，宽字符抽取仍是"线索级"结果（真实存在误报），返回里会说明。
    """
    results: list[dict[str, Any]] = []
    size = len(payload)
    index = 0
    while index + 1 < size:
        if wide and index % 2:  # 对齐约束只对宽字符生效：真实文件的 UTF-16 串可能落在奇数偏移
            index += 1
            continue
        if not wide and index > 0 and 0x20 <= payload[index - 1] <= 0x7E:
            # narrow 模式的起串护栏（第 20 轮就有的规则，重写时别丢）：
            # 前一字节还是 ASCII 可打印，说明这里更像纯 ASCII 串的中间，不是 UTF-16 起点。
            # 少了它，`b'HELLO\x00' + 'OK'.encode('utf-16-le')` 会从偏移 4 起读成 `OOK`。
            index += 1
            continue
        start = index
        chars: list[str] = []
        blocks: set[str] = set()
        while index + 1 < size:
            unit = payload[index] | (payload[index + 1] << 8)
            if 0xD800 <= unit <= 0xDBFF and index + 3 < size:  # 代理对
                low = payload[index + 2] | (payload[index + 3] << 8)
                if 0xDC00 <= low <= 0xDFFF:
                    char = chr(0x10000 + ((unit - 0xD800) << 10) + (low - 0xDC00))
                    if not is_text_char(char):
                        break
                    chars.append(char)
                    blocks.add(_script_block(ord(char)))
                    index += 4
                    continue
            char = chr(unit)
            if not is_text_char(char):
                break
            if not wide and unit > 0x7E:  # 低噪模式：只要 ASCII（高字节必为 0）
                break
            chars.append(char)
            blocks.add(_script_block(unit))
            index += 2
        need = minimum  # 宽字符不再强制 4：调用方显式 mode=utf16 + min_len=2 时就要 2
        if len(chars) >= need and (not wide or _blocks_coherent(blocks)):
            results.append({"offset": start, "text": "".join(chars)[:400], "encoding": "utf-16-le"})
        if index == start:
            index += 1
    return results


#: UTF-16 宽字符的"区段"划分（同段才算同一段文本；混合段一律不认，见 _scan_utf16le_text）
_BLOCKS: tuple[tuple[int, int, str], ...] = (
    (0x3000, 0x303F, "cjk-punct"),
    (0x3040, 0x30FF, "kana"),
    (0x3400, 0x4DBF, "cjk-ext-a"),
    (0x4E00, 0x9FFF, "cjk"),
    (0xAC00, 0xD7AF, "hangul"),
    (0xFF00, 0xFFEF, "fullwidth"),
    (0x0400, 0x04FF, "cyrillic"),
    (0x0590, 0x05FF, "hebrew"),
    (0x0600, 0x06FF, "arabic"),
    (0x00C0, 0x024F, "latin-ext"),
)


def _script_block(code: int) -> str:
    if code <= 0x7E:
        return "ascii"
    for low, high, name in _BLOCKS:
        if low <= code <= high:
            return name
    return f"other:{code:04x}"


def extract_strings(
    data: bytes,
    *,
    min_len: int = 4,
    mode: str = "both",
    limit: int = 80,
) -> list[dict[str, Any]]:
    """提取文本串（带 offset）：UTF-8（含中文）与 UTF-16LE，按 offset 排序。

    第 33 轮修正两件事：
    1. **中文不再丢**：原来只认 `32..126` 的 ASCII 字节，`这是中文UTF8串测试` 只捞出中间的 `UTF8`；
       UTF-16LE 中文（注册表/lnk/Office XML/PE 资源里到处都是）一条都不出。已改为字符级扫描。
    2. **噪声不许刷屏**：宽字符 UTF-16 抽取天然有误报，所以只在显式 `mode=utf16` 时开启，
       且加了对齐/同区段约束（`mode=both` 只做低噪的 ASCII-in-UTF16）。
    """

    try:
        payload = _as_bytes(data)
        minimum = max(1, int(min_len))
        cap = max(1, min(int(limit), MAX_MEMBERS))
        wanted = str(mode or "both").lower()

        # 文本段（UTF-8/ASCII）总是算出来：它既是输出的一部分，也是"UTF-16 错读"的参照物。
        # 只在 utf16 模式下不输出，但仍然要用来做影子去重（否则纯 ASCII 会被错读成 CJK）。
        text_hits = _scan_utf8_text(payload, minimum)

        if wanted in ("utf16", "utf-16", "utf16le"):
            # wide 模式同时保留 narrow 结果：`A\x00B\x00` 这种本来就该被 narrow 认出来，
            # 而 wide 会把 ASCII 字节对贪心合并成假 CJK（格式固有歧义），交给影子去重压掉。
            wide_hits = _scan_utf16le_text(payload, minimum, wide=True)
            narrow_hits = _scan_utf16le_text(payload, minimum, wide=False)
            merged = _drop_shadowed(text_hits + narrow_hits + wide_hits)
            results = [item for item in merged if item["encoding"] == "utf-16-le"]
        elif wanted == "ascii":
            results = _scan_ascii_only(payload, minimum)
        elif wanted == "both":
            results = _drop_shadowed(text_hits + _scan_utf16le_text(payload, minimum, wide=False))
        else:  # utf8 / utf-8 等
            results = text_hits

        results.sort(key=lambda item: (item["offset"], 0 if item["encoding"] == "ascii" else 1))
        return results[:cap]
    except Exception:  # noqa: BLE001
        return []


def _drop_shadowed(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """丢掉"其实是同一段 ASCII 被当成 UTF-16 读错了"的结果，并去掉彼此重叠的 utf-16 命中。

    为什么需要（第 33 轮实测）：
    1. **错读**：纯 ASCII 的字节按 UTF-16LE 读**必然**像 CJK（`'h','e'` → `0x6568` = '敨'，
       落在 CJK 主区），这是格式本身的歧义，不是实现错误。所以：含非 ASCII 字符的 utf-16 结果，
       若字节区间与某个 `ascii`/`utf-8` 结果重叠且长度不占优，就丢弃。
       注意**纯 ASCII 的 utf-16 结果不能压**——那是真的 narrow 命中（`M\\x00A\\x00`），
       只是偏移上恰好挨着某个 ASCII 串（实测踩到过：`IMARKER_UTF16` 被误压）。
    2. **重复**：wide 与 narrow 会命中同一段（`HELLO` 既是 `H\\x00...` 也可能被 wide 再读一次），
       按区间去重、保留最长的那个。
    """
    ascii_spans = [
        (item["offset"], item["offset"] + len(item["text"]), len(item["text"]))
        for item in results if item["encoding"] in ("ascii", "utf-8")
    ]
    kept: list[dict[str, Any]] = []
    for item in results:
        if item["encoding"] != "utf-16-le":
            kept.append(item)
            continue
        if all(ord(char) < 128 for char in item["text"]):
            kept.append(item)  # 真的 narrow 命中，不参与"错读"判定
            continue
        low = item["offset"]
        high = item["offset"] + 2 * len(item["text"])
        shadowed = any(
            not (high <= span_low or low >= span_high) and len(item["text"]) <= span_len + 2
            for span_low, span_high, span_len in ascii_spans
        )
        if not shadowed:
            kept.append(item)
    return _dedupe_overlaps(kept)


def _dedupe_overlaps(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一段文本被读成多个 utf-16 命中时，只留最长的那个。"""
    others = [item for item in results if item["encoding"] != "utf-16-le"]
    wide = [item for item in results if item["encoding"] == "utf-16-le"]
    wide.sort(key=lambda item: (-len(item["text"]), item["offset"]))
    kept_wide: list[dict[str, Any]] = []
    for item in wide:
        low = item["offset"]
        high = item["offset"] + 2 * len(item["text"])
        clash = False
        for other in kept_wide:
            other_low = other["offset"]
            other_high = other["offset"] + 2 * len(other["text"])
            if not (high <= other_low or low >= other_high):
                clash = True
                break
        if not clash:
            kept_wide.append(item)
    return others + kept_wide


_HASH_HEX_LENGTHS: dict[int, list[str]] = {
    8: ["crc32"],
    32: ["md5", "ntlm"],
    40: ["sha1"],
    56: ["sha224"],
    64: ["sha256"],
    96: ["sha384"],
    128: ["sha512"],
}


def hash_identify(text: str) -> dict[str, Any]:
    """按长度/前缀/字符集识别常见哈希类型（只给候选，不保证唯一）。"""

    try:
        value = str(text or "").strip()
        if not value:
            return {"ok": False, "length": 0, "charset": "other", "candidates": [], "note": "空输入"}
        candidates: list[str] = []
        charset = "other"
        if re.fullmatch(r"[0-9A-Fa-f]+", value):
            charset = "hex"
            candidates.extend(_HASH_HEX_LENGTHS.get(len(value), []))
        elif re.fullmatch(r"[A-Za-z0-9+/=_-]+", value):
            charset = "base64"
            base64_lengths = {24: ["md5-base64"], 28: ["sha1-base64"], 44: ["sha256-base64"], 88: ["sha512-base64"]}
            candidates.extend(base64_lengths.get(len(value), []))
        if value.startswith("$2a$") or value.startswith("$2b$") or value.startswith("$2y$"):
            candidates.append("bcrypt")
        if value.startswith("$1$"):
            candidates.append("md5crypt")
        if value.startswith("$5$"):
            candidates.append("sha256crypt")
        if value.startswith("$6$"):
            candidates.append("sha512crypt")
        if value.startswith("$argon2"):
            candidates.append("argon2")
        if re.fullmatch(r"\*[0-9A-Fa-f]{40}", value):
            candidates.append("mysql5")
        if re.fullmatch(r"[0-9A-Fa-f]{32}:[0-9A-Fa-f]{32}", value):
            candidates.extend(["lm-ntlm-pair"])
        if re.fullmatch(r"[0-9A-Fa-f]{16}", value):
            candidates.append("crc64?")
        if len(value) == 60 and re.fullmatch(r"[./A-Za-z0-9]{60}", value) and value.startswith("$2"):
            candidates.append("bcrypt")
        candidates = list(dict.fromkeys(candidates))
        note = "仅按格式启发式识别，不校验哈希内容" if candidates else "未识别到常见哈希格式"
        return {"ok": True, "length": len(value), "charset": charset, "candidates": candidates, "note": note}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, length=0, charset="other", candidates=[])


def hash_compute(
    data: bytes,
    algos: tuple[str, ...] = ("md5", "sha1", "sha256", "sha512", "crc32"),
) -> dict[str, Any]:
    """计算常见哈希（crc32 输出 8 位十六进制）。"""

    try:
        payload = _as_bytes(data)
        hashes: dict[str, str] = {}
        skipped: list[str] = []
        for algo in algos or ():
            name = str(algo or "").strip().lower()
            if not name:
                continue
            try:
                if name == "crc32":
                    hashes["crc32"] = f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"
                elif name == "adler32":
                    hashes["adler32"] = f"{zlib.adler32(payload) & 0xFFFFFFFF:08x}"
                elif hasattr(hashlib, name):
                    hashes[name] = hashlib.new(name, payload).hexdigest()
                else:
                    skipped.append(name)
            except (ValueError, TypeError):
                skipped.append(name)
        note = f"跳过未知算法：{', '.join(skipped)}" if skipped else ""
        return {"ok": True, "hashes": hashes, "note": note}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, hashes={})


# ===========================================================================
# 归档层：archive_info / archive_extract（路径穿越、zip bomb、加密）
# ===========================================================================


def _member_unsafe_reason(name: str) -> str:
    """成员路径安全检查：返回中文原因，安全返回空串。"""

    raw = str(name or "")
    normalized = raw.replace("\\", "/")
    if not normalized:
        return "空文件名"
    if normalized.startswith("/"):
        return "绝对路径"
    if re.match(r"^[A-Za-z]:", normalized):
        return "Windows 盘符路径"
    for part in normalized.split("/"):
        if part == "..":
            return "包含 .. 路径穿越"
    return ""


def _zip_encryption(info: zipfile.ZipInfo) -> str:
    """ZipInfo → none/zipcrypto/aes。"""

    encrypted = bool(info.flag_bits & 0x1)
    if not encrypted:
        return "none"
    extra = info.extra or b""
    index = 0
    while index + 4 <= len(extra):
        header_id, size = struct.unpack_from("<HH", extra, index)
        index += 4
        if header_id == 0x9901:  # AES extra field
            return "aes"
        index += size
    return "zipcrypto"


def _nested_kind(name: str) -> str:
    """按成员后缀猜测嵌套包类型。"""

    lower = str(name or "").lower()
    for suffix, kind in _NESTED_SUFFIXES.items():
        if lower.endswith(suffix):
            return kind
    return ""


def _load_archive_source(path_or_bytes: Any, name: str = "") -> tuple[bytes, str, str]:
    """读取归档来源 (data, name, note)；路径读盘上限 MAX_INPUT。"""

    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        data = bytes(path_or_bytes)
        note = ""
        if len(data) > MAX_INPUT:
            note = f"归档超过上限，仅读取前 {MAX_INPUT} 字节（原 {len(data)} 字节）"
            data = data[:MAX_INPUT]
        return data, name or "<bytes>", note
    target = Path(path_or_bytes)
    data, note = _read_limited(target)
    return data, name or target.name, note


def _detect_archive_format(data: bytes) -> str:
    """返回 zip/tar/tar.gz/tar.bz2/tar.xz/空串。"""

    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if data.startswith(b"\x1f\x8b"):
        try:
            if tarfile.is_tarfile(io.BytesIO(data)):
                return "tar.gz"
        except Exception:  # noqa: BLE001
            return ""
        return ""
    if data.startswith(b"BZh"):
        try:
            if tarfile.is_tarfile(io.BytesIO(data)):
                return "tar.bz2"
        except Exception:  # noqa: BLE001
            return ""
        return ""
    if data.startswith(b"\xfd7zXZ\x00"):
        try:
            if tarfile.is_tarfile(io.BytesIO(data)):
                return "tar.xz"
        except Exception:  # noqa: BLE001
            return ""
        return ""
    if len(data) >= 262 and data[257:262] == b"ustar":
        return "tar"
    try:
        if tarfile.is_tarfile(io.BytesIO(data)):
            return "tar"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _zip_members(data: bytes) -> tuple[list[dict[str, Any]], list[str], str, str]:
    """解析 zip 成员，返回 (members, encrypted_names, encryption, comment)。"""

    members: list[dict[str, Any]] = []
    encrypted_names: list[str] = []
    encryption = "none"
    comment = ""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        comment = archive.comment.decode("utf-8", errors="replace")[:200]
        for info in archive.infolist():
            member_encryption = _zip_encryption(info)
            encrypted = member_encryption != "none"
            if encrypted:
                encrypted_names.append(info.filename)
                encryption = "aes" if member_encryption == "aes" else ("zipcrypto" if encryption == "none" else encryption)
            ratio = round(info.file_size / max(1, info.compress_size), 3)
            members.append({
                "name": info.filename,
                "size": int(info.file_size),
                "compressed": int(info.compress_size),
                "encrypted": encrypted,
                "ratio": ratio,
            })
    return members, encrypted_names, encryption, comment


def _tar_members(data: bytes) -> list[dict[str, Any]]:
    """解析 tar 成员（tar/tar.gz/tar.bz2/tar.xz）。"""

    members: list[dict[str, Any]] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for info in archive.getmembers():
            members.append({
                "name": info.name,
                "size": int(info.size or 0),
                "compressed": 0,
                "encrypted": False,
                "ratio": 0.0,
            })
    return members


def archive_info(path_or_bytes: Any, name: str = "") -> dict[str, Any]:
    """归档结构信息：成员表/加密/注释/嵌套包/可疑项；不尝试解密。"""

    try:
        data, source_name, note = _load_archive_source(path_or_bytes, name)
        fmt = _detect_archive_format(data)
        if not fmt:
            sniffed = sniff(data, source_name)
            return _fail(
                f"unsupported-archive: {sniffed.get('kind', 'unknown')}",
                note="仅支持 zip/tar/tar.gz/tar.bz2/tar.xz；7z/rar 只识别格式，不解包",
            )
        encrypted_names: list[str] = []
        encryption = "none"
        comment = ""
        if fmt == "zip":
            members, encrypted_names, encryption, comment = _zip_members(data)
        else:
            members = _tar_members(data)
        total_size = sum(int(item["size"]) for item in members)
        nested = [
            {"name": item["name"], "kind": _nested_kind(item["name"])}
            for item in members
            if _nested_kind(item["name"])
        ]
        suspicious: list[str] = []
        for item in members:
            reason = _member_unsafe_reason(item["name"])
            if reason:
                suspicious.append(f"{item['name']}: {reason}")
            if item["ratio"] > _SUSPICIOUS_RATIO:
                suspicious.append(f"{item['name']}: 压缩比 {item['ratio']} 过高（疑似 zip bomb）")
            if item["size"] > 100 * 1024 * 1024:
                suspicious.append(f"{item['name']}: 解压后 {item['size']} 字节过大")
            if item["encrypted"]:
                suspicious.append(f"{item['name']}: 加密成员（不尝试破解）")
        if len(members) > MAX_MEMBERS:
            suspicious.append(f"成员数 {len(members)} 超过上限 {MAX_MEMBERS}")
        extra_note = []
        if note:
            extra_note.append(note)
        if encrypted_names:
            extra_note.append(f"发现 {len(encrypted_names)} 个加密成员，本工具不做密码破解")
        return {
            "ok": True,
            "format": fmt,
            "encrypted": bool(encrypted_names),
            "encrypted_members": encrypted_names,
            "encryption": encryption,
            "members": members,
            "count": len(members),
            "total_size": total_size,
            "comment": comment,
            "nested": nested,
            "suspicious": suspicious,
            "note": "；".join(extra_note),
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def _allowed_extract_root(outdir: Path) -> bool:
    """解压目标只允许在 DATA_DIR 或当前工作目录之下。"""

    try:
        allowed: list[Path] = [Path.cwd().resolve()]
        try:
            allowed.append(Path(paths.DATA_DIR).expanduser().resolve())
        except Exception:  # noqa: BLE001
            pass
        for root in allowed:
            if outdir == root or outdir.is_relative_to(root):
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def archive_extract(
    path: Any,
    outdir: Any,
    *,
    overwrite: bool = False,
    max_total: int = 200 * 1024 * 1024,
    max_members: int = 2000,
) -> dict[str, Any]:
    """安全解包（拒绝穿越/盘符/符号链接、限制成员与解压总量、超比例中止）。

    加密包不尝试解密，直接返回 ok=False 与中文说明；目标目录必须在
    ``dah.paths.DATA_DIR`` 或当前工作目录之下。
    """

    extracted: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    total_size = 0
    fatal = ""
    try:
        data, source_name, _note = _load_archive_source(path, "")
        fmt = _detect_archive_format(data)
        if not fmt:
            return _fail(
                "unsupported-archive",
                note="仅支持 zip/tar/tar.gz/tar.bz2/tar.xz；7z/rar 只识别格式，不解包",
                outdir=str(outdir),
                extracted=[],
                skipped=[],
                total_size=0,
            )
        if fmt == "zip":
            members, encrypted_names, _encryption, _comment = _zip_members(data)
            if encrypted_names:
                return _fail(
                    "加密包需要密码；本工具不做破解",
                    note="检测到加密成员；请使用你有授权的密码/工具，DAH 不做爆破或解密",
                    encrypted_members=encrypted_names,
                    outdir=str(outdir),
                    extracted=[],
                    skipped=[{"name": item, "reason": "加密成员（不解密）"} for item in encrypted_names],
                    total_size=0,
                )
        else:
            members = _tar_members(data)

        out_root = Path(outdir).expanduser()
        try:
            resolved_out = out_root.resolve()
        except OSError as exc:
            return _fail(exc, outdir=str(out_root), extracted=[], skipped=[], total_size=0)
        if not _allowed_extract_root(resolved_out):
            return _fail(
                "outdir-escape",
                note="解压目标只允许在 dah.paths.DATA_DIR 或当前工作目录之下",
                outdir=str(resolved_out),
                extracted=[],
                skipped=[],
                total_size=0,
            )
        resolved_out.mkdir(parents=True, exist_ok=True)

        limit_total = max(0, int(max_total))
        limit_members = max(1, int(max_members))
        if fmt == "zip":
            archive_context = zipfile.ZipFile(io.BytesIO(data))
            member_objects: list[Any] = list(archive_context.infolist())
            is_zip = True
        else:
            archive_context = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
            member_objects = list(archive_context.getmembers())
            is_zip = False

        try:
            for index, info in enumerate(member_objects):
                if index >= limit_members:
                    fatal = f"成员数超过上限 {limit_members}，已中止"
                    skipped.append({"name": getattr(info, "filename", getattr(info, "name", "?")), "reason": fatal})
                    break
                name = getattr(info, "filename", None) or getattr(info, "name", "") or ""
                unsafe = _member_unsafe_reason(name)
                if unsafe:
                    skipped.append({"name": name, "reason": unsafe})
                    continue
                if not is_zip:
                    if info.issym() or info.islnk():
                        skipped.append({"name": name, "reason": "符号链接/硬链接（拒绝）"})
                        continue
                else:
                    mode = (getattr(info, "external_attr", 0) or 0) >> 16
                    if (mode & 0o170000) == 0o120000:
                        skipped.append({"name": name, "reason": "符号链接（拒绝）"})
                        continue
                size = int(getattr(info, "file_size", getattr(info, "size", 0)) or 0)
                compressed = int(getattr(info, "compress_size", 0) or 0)
                if compressed > 0 and size / max(1, compressed) > MAX_RATIO:
                    fatal = f"{name} 压缩比 > {MAX_RATIO}，疑似 zip bomb，已中止"
                    skipped.append({"name": name, "reason": fatal})
                    break
                if total_size + size > limit_total:
                    fatal = f"解压总量超过 max_total={limit_total}，已中止"
                    skipped.append({"name": name, "reason": fatal})
                    break
                target = (resolved_out / Path(*[part for part in name.replace("\\", "/").split("/") if part])).resolve()
                if not (target == resolved_out or target.is_relative_to(resolved_out)):
                    skipped.append({"name": name, "reason": "解压路径逃逸"})
                    continue
                if target.exists() and not overwrite:
                    skipped.append({"name": name, "reason": "已存在（overwrite=False）"})
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                try:
                    if is_zip:
                        with archive_context.open(info) as source:  # type: ignore[union-attr]
                            with target.open("wb") as sink:
                                while True:
                                    chunk = source.read(64 * 1024)
                                    if not chunk:
                                        break
                                    written += len(chunk)
                                    if total_size + written > limit_total:
                                        fatal = f"解压总量超过 max_total={limit_total}，已中止"
                                        raise ValueError(fatal)
                                    sink.write(chunk)
                    else:
                        source = archive_context.extractfile(info)  # type: ignore[union-attr]
                        if source is None:
                            skipped.append({"name": name, "reason": "无法读取成员（可能是目录/特殊文件）"})
                            continue
                        with source, target.open("wb") as sink:
                            while True:
                                chunk = source.read(64 * 1024)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if total_size + written > limit_total:
                                    fatal = f"解压总量超过 max_total={limit_total}，已中止"
                                    raise ValueError(fatal)
                                sink.write(chunk)
                except Exception as exc:  # noqa: BLE001
                    skipped.append({"name": name, "reason": f"写入失败：{type(exc).__name__}: {exc}"})
                    if target.exists() and target.is_file():
                        try:
                            target.unlink()
                        except OSError:
                            pass
                    continue
                total_size += written
                extracted.append({"name": name, "size": written, "path": str(target)})
        finally:
            try:
                archive_context.close()
            except Exception:  # noqa: BLE001
                pass

        if fatal and not extracted:
            return _fail("archive-limit: " + fatal, note="命中安全限制，已中止解包", outdir=str(resolved_out),
                         extracted=extracted, skipped=skipped, total_size=total_size)
        return {
            "ok": not fatal,
            "outdir": str(resolved_out),
            "extracted": extracted,
            "skipped": skipped,
            "total_size": total_size,
            "error": fatal,
            "note": "已解压（源文件未执行）" if not fatal else fatal,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, outdir=str(outdir), extracted=extracted, skipped=skipped, total_size=total_size)


# ===========================================================================
# 二进制取证：PE / ELF / Mach-O / pyc / png / pdf / jwt
# ===========================================================================


def _pe_rva_to_offset(rva: int, sections: Sequence[dict[str, Any]]) -> int:
    """PE RVA → 文件偏移；找不到返回 -1。"""

    if rva <= 0:
        return -1
    for section in sections:
        vaddr = int(section.get("vaddr", 0) or 0)
        span = max(int(section.get("vsize", 0) or 0), int(section.get("rawsize", 0) or 0))
        if vaddr <= rva < vaddr + max(1, span):
            return int(section.get("rawptr", 0) or 0) + (rva - vaddr)
    return -1


def _pe_info(data: bytes) -> dict[str, Any]:
    """PE 解析（节表/导入/overlay/加壳启发式）。"""

    if len(data) < 0x40 or data[:2] != b"MZ":
        return _fail("not-pe", note="缺少 MZ 头")
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if e_lfanew < 0 or e_lfanew > len(data) - 24 or data[e_lfanew:e_lfanew + 4] != b"PE\x00\x00":
        return _fail("not-pe", note="缺少 PE 签名")
    coff = e_lfanew + 4
    machine, nsec, timestamp, _ptr_sym, _num_sym, size_opt, _chars = struct.unpack_from("<HHIIIHH", data, coff)
    opt = coff + 20
    if opt + 2 > len(data):
        return _fail("bad-pe", note="可选头越界")
    magic = struct.unpack_from("<H", data, opt)[0]
    bits = 64 if magic == 0x20B else 32 if magic == 0x10B else 32
    entry = struct.unpack_from("<I", data, opt + 0x10)[0] if opt + 0x14 <= len(data) else 0
    image_base = struct.unpack_from("<Q" if bits == 64 else "<I", data, opt + (0x18 if bits == 64 else 0x1C))[0] if opt + 0x20 <= len(data) else 0
    section_table = opt + size_opt
    sections: list[dict[str, Any]] = []
    for index in range(min(int(nsec), 96)):
        offset = section_table + index * 40
        if offset + 40 > len(data):
            break
        raw_name = data[offset:offset + 8]
        name = raw_name.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", data, offset + 8)
        characteristics = struct.unpack_from("<I", data, offset + 36)[0]
        section_bytes = data[rawptr:rawptr + rawsize] if rawptr and rawsize and rawptr < len(data) else b""
        sections.append({
            "name": name,
            "vsize": int(vsize),
            "rawsize": int(rawsize),
            "entropy": shannon(section_bytes),
            "flags": f"0x{characteristics:08x}",
            "vaddr": int(vaddr),
            "rawptr": int(rawptr),
            "chars": int(characteristics),
        })
    data_dir = opt + (112 if bits == 64 else 96)
    directories: list[tuple[int, int]] = []
    for index in range(16):
        offset = data_dir + index * 8
        if offset + 8 > len(data):
            directories.append((0, 0))
            continue
        directories.append(struct.unpack_from("<II", data, offset))
    imports: list[str] = []
    if len(directories) > 1 and directories[1][0]:
        import_offset = _pe_rva_to_offset(directories[1][0], sections)
        if 0 <= import_offset < len(data):
            cursor = import_offset
            for _ in range(256):
                if cursor + 20 > len(data):
                    break
                original, _stamp, _fwd, name_rva, _first = struct.unpack_from("<IIIII", data, cursor)
                if not any((original, name_rva)):
                    break
                name_offset = _pe_rva_to_offset(name_rva, sections)
                if 0 <= name_offset < len(data):
                    raw = data[name_offset:name_offset + 128].split(b"\x00", 1)[0]
                    dll = raw.decode("ascii", errors="replace")
                    if dll:
                        imports.append(dll)
                cursor += 20
    dotnet = bool(len(directories) > 14 and directories[14][0])
    end_of_sections = max(
        (int(section["rawptr"]) + int(section["rawsize"]) for section in sections if section["rawptr"]), default=0
    )
    overlay: dict[str, Any] | None = None
    if 0 < end_of_sections < len(data):
        tail = data[end_of_sections:]
        overlay = {"size": len(tail), "entropy": shannon(tail)}
    arch, bits_from_machine = _PE_MACHINE.get(machine, ("unknown", bits))
    if magic in (0x10B, 0x20B):
        bits = 64 if magic == 0x20B else 32
    reasons: list[str] = []
    packer = ""
    suspicious_names = {
        "upx0": "upx", "upx1": "upx", "upx2": "upx", ".aspack": "aspack",
        ".packed": "packed", ".vmp0": "vmp", ".vmp1": "vmp", ".themida": "themida",
        ".enigma": "enigma", ".mpress": "mpress",
    }
    for section in sections:
        lowered = str(section["name"]).lower()
        if lowered in suspicious_names:
            reasons.append(f"节名 {section['name']} 命中加壳特征")
            packer = packer or suspicious_names[lowered]
    executable_entropies = [
        float(section["entropy"]) for section in sections
        if int(section["chars"]) & 0x20000000 or str(section["name"]).lower().startswith(("upx", ".text"))
    ]
    if executable_entropies and sum(executable_entropies) / len(executable_entropies) > 7.2:
        reasons.append("可执行节平均熵 > 7.2（疑似压缩/加密壳）")
    if len(imports) < 8:
        reasons.append(f"导入 DLL 数 {len(imports)} < 8（可能是加壳/静态链接）")
    if sections:
        last = sections[-1]
        if int(last["vaddr"]) <= entry < int(last["vaddr"]) + max(int(last["vsize"]), int(last["rawsize"])):
            reasons.append("入口点落在最后一个节")
        for section in sections:
            if int(section["chars"]) & 0x80000000 and int(section["vaddr"]) <= entry < int(section["vaddr"]) + max(int(section["vsize"]), int(section["rawsize"])):
                reasons.append("入口点落在可写节")
                break
    for section in sections:
        if int(section["rawsize"]) > 0 and int(section["vsize"]) / max(1, int(section["rawsize"])) > 3:
            reasons.append(f"节 {section['name']} vsize/rawsize > 3（可能是壳展开区）")
            break
    if overlay and overlay["entropy"] > 7.2:
        reasons.append("overlay 熵 > 7.2（尾部可能附加加密数据）")
    if b"UPX!" in data:
        reasons.append("发现 UPX! 标记")
        packer = packer or "upx"
    note = "PE 结构解析；packed 为启发式判断，不是确定结论"
    return {
        "ok": True,
        "format": "pe",
        "arch": arch if arch != "unknown" else ("x86-64" if bits == 64 else "i386"),
        "bits": bits,
        "entry": int(entry),
        "image_base": int(image_base),
        "timestamp": _iso_from_unix(timestamp),
        "sections": [{key: section[key] for key in ("name", "vsize", "rawsize", "entropy", "flags")} for section in sections],
        "imports": {"dlls": imports, "count": len(imports)},
        "overlay": overlay,
        "packed": {"likely": bool(reasons), "reasons": reasons, "packer": packer},
        "dotnet": dotnet,
        "note": note,
    }


def _elf_info(data: bytes) -> dict[str, Any]:
    """ELF 基础解析（class/endian/type/machine/entry/解释器/节数/UPX!）。"""

    if len(data) < 20 or data[:4] != b"\x7fELF":
        return _fail("not-elf", note="缺少 ELF 魔数")
    ei_class = data[4]
    ei_data = data[5]
    bits = 64 if ei_class == 2 else 32
    endian = "<" if ei_data == 1 else ">"
    if len(data) < (64 if bits == 64 else 52):
        return _fail("bad-elf", note="ELF 头不完整")
    e_type = struct.unpack_from(endian + "H", data, 16)[0]
    e_machine = struct.unpack_from(endian + "H", data, 18)[0]
    if bits == 64:
        entry = struct.unpack_from(endian + "Q", data, 24)[0]
        shoff = struct.unpack_from(endian + "Q", data, 40)[0]
        shentsize = struct.unpack_from(endian + "H", data, 58)[0]
        shnum = struct.unpack_from(endian + "H", data, 60)[0]
    else:
        entry = struct.unpack_from(endian + "I", data, 24)[0]
        shoff = struct.unpack_from(endian + "I", data, 32)[0]
        shentsize = struct.unpack_from(endian + "H", data, 46)[0]
        shnum = struct.unpack_from(endian + "H", data, 48)[0]
    section_count = int(shnum) if shoff and shentsize else 0
    interpreter = ""
    match = re.search(rb"/(?:lib64/|lib/)[^\x00]{0,80}", data)
    if match:
        interpreter = match.group(0).decode("ascii", errors="replace")
    upx = b"UPX!" in data
    reasons: list[str] = []
    if upx:
        reasons.append("发现 UPX! 标记")
    if len(data) > 64 and shannon(data[64:]) > 7.2:
        reasons.append("ELF 主体熵高（可能被压缩/加密）")
    return {
        "ok": True,
        "format": "elf",
        "arch": _ELF_MACHINE.get(e_machine, "unknown"),
        "bits": bits,
        "entry": int(entry),
        "timestamp": "",
        "sections": [],
        "section_count": section_count,
        "interpreter": interpreter,
        "imports": {"dlls": [], "count": 0},
        "overlay": None,
        "packed": {"likely": bool(reasons), "reasons": reasons, "packer": "upx" if upx else ""},
        "dotnet": False,
        "note": f"ELF type={e_type}, endian={'little' if endian == '<' else 'big'}，节数={section_count}",
    }


def _macho_info(data: bytes) -> dict[str, Any]:
    """Mach-O 基础解析（magic/cputype/ncmds，能解析多少算多少）。"""

    if len(data) < 28:
        return _fail("not-macho", note="Mach-O 头不完整")
    magic = data[:4]
    if magic in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe"):
        bits = 32
        endian = ">" if magic == b"\xfe\xed\xfa\xce" else "<"
    elif magic in (b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe"):
        bits = 64
        endian = ">" if magic == b"\xfe\xed\xfa\xcf" else "<"
    else:
        return _fail("not-macho", note="未知 Mach-O magic")
    cputype = struct.unpack_from(endian + "I", data, 4)[0]
    filetype = struct.unpack_from(endian + "I", data, 12)[0]
    ncmds = struct.unpack_from(endian + "I", data, 16)[0]
    sizeofcmds = struct.unpack_from(endian + "I", data, 20)[0]
    arch = _MACHO_CPU.get(cputype, "unknown")
    return {
        "ok": True,
        "format": "macho",
        "arch": arch,
        "bits": bits,
        "entry": 0,
        "timestamp": "",
        "sections": [],
        "filetype": int(filetype),
        "ncmds": int(ncmds),
        "sizeofcmds": int(sizeofcmds),
        "imports": {"dlls": [], "count": 0},
        "overlay": None,
        "packed": {"likely": False, "reasons": [], "packer": ""},
        "dotnet": False,
        "note": f"Mach-O 头解析：filetype={filetype}, ncmds={ncmds}；load commands 未做深度解析",
    }


def bin_info(data: bytes) -> dict[str, Any]:
    """PE/ELF/Mach-O 统一入口；只做结构与启发式，不执行文件。"""

    try:
        payload = _as_bytes(data)
        if len(payload) < 4:
            return _fail("too-small", note="输入不足 4 字节")
        if payload[:2] == b"MZ":
            return _pe_info(payload)
        if payload[:4] == b"\x7fELF":
            return _elf_info(payload)
        if payload[:4] in (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                           b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
            return _macho_info(payload)
        return _fail("unsupported-executable", note="不是 PE/ELF/Mach-O")
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def pyc_info(data: bytes) -> dict[str, Any]:
    """Python .pyc 头解析（版本/flags/mtime/source_size）；不反编译。"""

    try:
        payload = _as_bytes(data)
        if len(payload) < 8:
            return _fail("too-small", note="pyc 头不足 8 字节")
        magic_int = int.from_bytes(payload[:4], "little")
        version = _PYC_MAGIC.get(magic_int) or ("current" if magic_int == _current_pyc_magic() else "unknown")
        if version == "current":
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
        flags = 0
        mtime = 0
        source_size = 0
        if version != "unknown" and version not in ("2.7",):
            if len(payload) >= 16:
                flags, mtime, source_size = struct.unpack_from("<III", payload, 4)
        elif version == "2.7":
            if len(payload) >= 8:
                mtime = struct.unpack_from("<I", payload, 4)[0]
        note = "不反编译；同类工具见技巧 pyc-decompile"
        return {
            "ok": True,
            "version": version,
            "magic": "0x" + payload[:4].hex(),
            "flags": int(flags),
            "mtime": _iso_from_unix(mtime),
            "source_size": int(source_size),
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def _png_text_from_chunk(chunk_type: bytes, body: bytes) -> tuple[str, str] | None:
    """解析 tEXt/zTXt/iTXt，返回 (key, value) 或 None。"""

    try:
        if chunk_type == b"tEXt":
            key, _, value = body.partition(b"\x00")
            return key.decode("latin-1", errors="replace"), value.decode("utf-8", errors="replace")
        if chunk_type == b"zTXt":
            key, _, rest = body.partition(b"\x00")
            if not rest:
                return None
            compressed = rest[1:]
            value = zlib.decompress(compressed).decode("utf-8", errors="replace")
            return key.decode("latin-1", errors="replace"), value
        if chunk_type == b"iTXt":
            key, _, rest = body.partition(b"\x00")
            if len(rest) < 2:
                return None
            compressed_flag = rest[0]
            _method = rest[1]
            rest = rest[2:]
            _language, _, rest = rest.partition(b"\x00")
            _translated, _, text = rest.partition(b"\x00")
            if compressed_flag:
                text = zlib.decompress(text)
            return key.decode("latin-1", errors="replace"), text.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None
    return None


def png_info(data: bytes) -> dict[str, Any]:
    """PNG 结构：IHDR/chunks/文本块/IEND 后尾随数据。"""

    try:
        payload = _as_bytes(data)
        if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            return _fail("not-png", note="缺少 PNG 签名")
        offset = 8
        width = height = bit_depth = color_type = 0
        chunks: list[dict[str, Any]] = []
        texts: dict[str, str] = {}
        trailing_bytes = 0
        trailing_kind = ""
        iend_end = None
        while offset + 8 <= len(payload):
            length = struct.unpack_from(">I", payload, offset)[0]
            chunk_type = payload[offset + 4:offset + 8]
            body_start = offset + 8
            body_end = body_start + length
            if body_end > len(payload):
                break
            body = payload[body_start:body_end]
            chunks.append({"type": chunk_type.decode("latin-1", errors="replace"), "size": int(length)})
            if chunk_type == b"IHDR" and len(body) >= 13:
                width, height, bit_depth, color_type = struct.unpack_from(">IIBB", body, 0)
            elif chunk_type in (b"tEXt", b"zTXt", b"iTXt"):
                parsed = _png_text_from_chunk(chunk_type, body)
                if parsed:
                    texts[parsed[0]] = parsed[1][:400]
            offset = body_end + 4
            if chunk_type == b"IEND":
                iend_end = offset
                break
        if iend_end is not None and iend_end < len(payload):
            trailing = payload[iend_end:]
            trailing_bytes = len(trailing)
            if trailing.startswith((b"PK\x03\x04", b"PK\x05\x06")):
                trailing_kind = "zip"
            elif trailing.startswith(b"\x89PNG\r\n\x1a\n"):
                trailing_kind = "png"
            else:
                trailing_kind = "unknown"
        elif iend_end is None:
            trailing_kind = ""
        note = "解析 PNG 结构；文本块可能含敏感信息" if texts else "解析 PNG 结构"
        if trailing_bytes:
            note += f"；IEND 后仍有 {trailing_bytes} 字节尾随数据"
        return {
            "ok": True,
            "width": int(width),
            "height": int(height),
            "bit_depth": int(bit_depth),
            "color_type": int(color_type),
            "chunks": chunks,
            "text": texts,
            "trailing_bytes": trailing_bytes,
            "trailing_kind": trailing_kind,
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def pdf_info(data: bytes) -> dict[str, Any]:
    """PDF 基础取证：版本/对象数/Encrypt/JS/EmbeddedFile。"""

    try:
        payload = _as_bytes(data)
        match = re.search(rb"%PDF-(\d+\.\d+)", payload)
        if not match:
            return _fail("not-pdf", note="缺少 %PDF- 头")
        version = match.group(1).decode("ascii", errors="replace")
        objects = len(re.findall(rb"\d+\s+\d+\s+obj\b", payload))
        encrypted = b"/Encrypt" in payload
        has_js = b"/JS" in payload or b"/JavaScript" in payload
        has_embedded = b"/EmbeddedFile" in payload
        note = "只做结构扫描，不执行 PDF 内的 JS/动作"
        if encrypted:
            note += "；检测到 /Encrypt（不尝试解密）"
        return {
            "ok": True,
            "version": version,
            "objects": objects,
            "encrypted": encrypted,
            "has_js": has_js,
            "has_embedded": has_embedded,
            "bytes": len(payload),
            "note": note,
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def _b64url_decode(segment: str) -> bytes:
    """JWT 段：base64url 无填充解码。"""

    clean = re.sub(r"\s+", "", str(segment or "")).replace("-", "+").replace("_", "/")
    return base64.b64decode(_b64pad(clean))


def jwt_decode(text: str) -> dict[str, Any]:
    """解析 JWT header/payload；只解码，不校验签名。"""

    try:
        value = str(text or "").strip()
        parts = value.split(".")
        if len(parts) < 2:
            return _fail("bad-jwt", note="JWT 至少需要 header.payload 两段")
        try:
            header = json.loads(_b64url_decode(parts[0]).decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return _fail(f"header 解析失败: {exc}", note="header 不是合法 JSON")
        try:
            payload = json.loads(_b64url_decode(parts[1]).decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return _fail(f"payload 解析失败: {exc}", note="payload 不是合法 JSON")
        if not isinstance(header, dict) or not isinstance(payload, dict):
            return _fail("bad-jwt", note="header/payload 必须是 JSON 对象")
        signature = parts[2] if len(parts) > 2 else ""
        alg = str(header.get("alg", ""))
        warnings: list[str] = []
        if not alg:
            warnings.append("缺少 alg")
        if alg.lower() == "none":
            warnings.append("alg=none（无签名，不可信）")
        if not signature:
            warnings.append("签名为空（不校验签名）")
        return {
            "ok": True,
            "header": header,
            "payload": payload,
            "signature_len": len(_b64url_decode(signature)) if signature else 0,
            "alg": alg,
            "warnings": warnings,
            "note": "只解析不校验签名；不要把解析结果当作已认证身份",
        }
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


# ===========================================================================
# 技巧库：TECHNIQUES / match_techniques / seed_techniques
# ===========================================================================


def _technique(
    tech_id: str,
    name: str,
    signals: Sequence[str],
    steps: Sequence[str],
    notes: str,
    risk: str = "safe",
) -> dict[str, Any]:
    """构造一条技巧记录（固定六键，便于契约测试）。"""

    return {
        "id": tech_id,
        "name": name,
        "signals": [str(item) for item in signals],
        "steps": [str(item) for item in steps],
        "notes": str(notes),
        "risk": risk,
    }


TECHNIQUES: tuple[dict[str, Any], ...] = (
    _technique("b64-gzip", "Base64 外套 + GZip 压缩", ["base64", "gzip", "b64", "压缩"],
               ["先 base64 解码得到二进制", "识别 1f 8b 头后用 gzip 解压", "如仍有编码则重复 decode_auto"],
               "CTF/样本分析中常见的“外层文本、内层压缩”做法；注意解压炸弹。"),
    _technique("multi-base", "多重 Base 编码（base64/base32/base85 混合）", ["base64", "base32", "base85", "多重编码"],
               ["逐层识别字母表", "每层解码后重新打分", "用 decode_auto 的 chain 记录链"],
               "层数多时人工容易漏；本工具深度上限 6。"),
    _technique("hex-url", "Hex + URL 双重编码", ["hex", "url", "%", "百分号"],
               ["先 hex 解码", "再 URL 解码", "最后按文本打分确认"],
               "常见于日志/告警 IOC 的转义。"),
    _technique("rot13-caesar", "ROT13 / 凯撒位移", ["rot13", "caesar", "凯撒", "位移"],
               ["用 caesar_bruteforce 扫描 25 个位移", "按可读性分数取最高", "确认后记录 shift"],
               "只对字母生效，数字/中文不变。"),
    _technique("atbash", "Atbash 字母镜像", ["atbash", "镜像"],
               ["把 A↔Z、B↔Y 反向映射", "再用 score_text 复核"],
               "常与凯撒组合；反向映射属于对称操作。"),
    _technique("morse", "摩斯码", ["morse", "摩斯", ".-"],
               ["按 . - 识别码点", "/、|、双空格分词", "映射为字母/数字"],
               "未知码点用 ? 标记；大小写按大写输出。"),
    _technique("binary", "二进制位串", ["binary", "二进制", "01"],
               ["去掉空白只保留 0/1", "每 8 位转 1 字节", "按文本编码解码"],
               "长度不是 8 的倍数时不能直接按字节解。"),
    _technique("unicode-escape", "Unicode/反斜杠转义", ["unicode_escape", "\\u", "\\x", "转义"],
               ["识别 \\uXXXX/\\xNN 序列", "还原为字符", "中文文本注意代理对"],
               "常见于 Java/JS/配置转义。"),
    _technique("quoted-printable", "Quoted-Printable 编码", ["quoted_printable", "=E4", "QP"],
               ["按 =HH 与软换行解码", "UTF-8 重新组装"],
               "邮件与 MIME 常见。"),
    _technique("jwt-check", "JWT 结构与 alg 检查", ["jwt", "eyJ", "alg"],
               ["base64url 解 header/payload", "检查 alg=none 或缺失", "只解码不校验签名"],
               "解析结果不能当作已认证身份；不要用弱密钥自签冒充。"),
    _technique("single-byte-xor", "单字节 XOR 爆破", ["xor", "单字节", "异或"],
               ["对 key 0..255 全扫", "按可打印比例/文本打分排序", "人工确认明文"],
               "也是常见混淆；对 UTF-8 文本需看多字节结构。"),
    _technique("repeating-xor-known-plaintext", "重复 XOR 已知明文攻击", ["xor", "重复", "known-plaintext"],
               ["推测明文片段", "用已知片段推 key 周期", "校验其余字节"],
               "需要已知明文；本工具不做自动破解承诺。", "needs-tools"),
    _technique("zip-fake-encryption", "ZIP 伪加密", ["zip", "伪加密", "encrypted"],
               ["检查本地/中央目录 flag 位是否一致", "对比数据段是否可解压", "修复加密位后再解压"],
               "仅分析自己有权处理的文件；不绕过真实密码。"),
    _technique("zip-bomb", "ZIP 炸弹/高压缩比", ["zip", "bomb", "压缩比", "高压缩比"],
               ["查看 file_size/compress_size 比例", "超过 200 倍中止", "设置 max_total/max_members"],
               "解压前必须设上限；不要在有资源限制的环境盲解。"),
    _technique("nested-archive", "嵌套压缩包", ["nested", "嵌套", "zip", "tar"],
               ["列出成员后缀", "识别 zip/gz/tar 等嵌套包", "逐层解到隔离目录"],
               "嵌套包可绕过单层扫描。"),
    _technique("png-trailing-data", "PNG IEND 后尾随数据", ["png", "trailing", "尾随"],
               ["定位 IEND", "计算 IEND 后剩余字节", "按魔数判断附加数据"],
               "尾随可能是合法附加数据，也可能是隐藏文件。"),
    _technique("png-text-chunk", "PNG 文本块藏信息", ["png", "tEXt", "zTXt", "iTXt"],
               ["读取 tEXt/zTXt/iTXt", "解压 zTXt/iTXt", "检查注释/作者字段"],
               "文本块常被用于隐藏提示或元数据。"),
    _technique("jpg-appended-zip", "JPG 尾部附加 ZIP", ["jpg", "jpeg", "zip", "尾随"],
               ["找 FFD9 结束符", "检查其后是否有 PK 头", "按偏移提取并单独分析"],
               "图片阅读器通常忽略尾部数据。"),
    _technique("pdf-embedded-js", "PDF 内嵌 JS/动作", ["pdf", "/JS", "JavaScript", "/OpenAction"],
               ["搜索 /JS 与 /JavaScript", "检查 /OpenAction", "静态分析，不执行 JS"],
               "只做静态取证；不运行 PDF 脚本。"),
    _technique("pe-upx-unpack", "PE UPX 脱壳", ["pe", "upx", "UPX!", "加壳"],
               ["确认 UPX0/UPX1 节与 UPX! 标记", "先静态看入口/节熵", "脱壳需合法工具，本工具不解包"],
               "脱壳属于逆向工具链；DAH 只报线索。", "needs-tools"),
    _technique("pe-high-entropy-packed", "PE 高熵加壳", ["pe", "高熵", "packed", "加壳"],
               ["统计可执行节熵", ">7.2 提示压缩/加密壳", "结合导入数与入口节判断"],
               "高熵也可能是资源/压缩配置；只报启发式。"),
    _technique("pe-dotnet", "PE .NET 程序", ["pe", "dotnet", ".NET", "COM"],
               ["检查 COM descriptor 数据目录", "看是否引用 mscoree", "常用 dnSpy/ILSpy 静态阅读"],
               "本工具不执行/不反编译 .NET。"),
    _technique("pe-overlay", "PE Overlay 附加数据", ["pe", "overlay", "附加数据"],
               ["计算最后一个节 raw 结束位置", "统计尾部大小/熵", "检查是否内嵌 ZIP/配置"],
               "安装器/自解压包常见；不一定是恶意。"),
    _technique("pyc-version", "pyc 版本识别", ["pyc", "magic", "版本"],
               ["读前 4 字节 magic", "映射 Python 版本", "再读 flags/mtime/source_size"],
               "版本不匹配时导入会失败；本工具不反编译。"),
    _technique("pyc-decompile", "pyc 反编译（外部工具）", ["pyc", "反编译", "decompile"],
               ["先确认版本", "使用匹配版本的合法反编译器", "反编译结果仅作分析参考"],
               "DAH 不内置反编译；需用你有权使用的工具。", "needs-tools"),
    _technique("elf-packed", "ELF 加壳/压缩", ["elf", "upx", "高熵", "加壳"],
               ["检查 UPX! 魔数", "看节头数量/入口", "高熵提示压缩或加密壳"],
               "ELF 壳形态多；只报启发式。"),
    _technique("gzip-header-check", "GZip 头校验", ["gzip", "1f8b", "头"],
               ["检查 1f 8b 08", "按 deflate 解压", "校验 CRC/ISIZE"],
               "头对但数据坏时可能是截断/拼接。"),
    _technique("base64-padding", "Base64 padding 修复", ["base64", "padding", "补全"],
               ["去掉空白", "按长度补 = 到 4 的倍数", "解码后按文本打分"],
               "缺 padding 是常见“看起来解不开”的原因。"),
    _technique("url-double-encoding", "URL 双重编码", ["url", "%25", "双重编码"],
               ["先解一层百分号", "检查是否仍有 %XX", "最多重复 2-3 层并记录"],
               "日志/网关转发时常见。"),
    _technique("html-entity", "HTML 实体编码", ["html", "&amp;", "实体"],
               ["html.unescape 解码", "保留原始字符集", "检查是否二次编码"],
               "网页抓取/邮件中常见。"),
    _technique("zero-width", "零宽字符隐藏", ["zero-width", "\\u200b", "隐藏"],
               ["扫描 U+200B/200C/200D/FEFF", "按顺序提取/还原", "检查文本长度异常"],
               "肉眼不可见，适合隐写标记。"),
    _technique("high-entropy", "高熵=加密/压缩判据", ["high-entropy", "熵", "加密"],
               ["计算整体与分块熵", ">7.2 提示加密/压缩/加壳", "结合文件头与 strings 判断"],
               "高熵只是线索，压缩数据同样高熵。"),
    _technique("charcode-shift", "字符码平移（charcode shift）", ["charcode", "平移", "ord"],
               ["对每个字符码 +/- 常量", "限制在可打印范围", "枚举常见 shift"],
               "与凯撒不同，它作用于所有字符码点。"),
    _technique("base64-lsb", "Base64 字符串里藏 LSB", ["base64", "lsb", "隐写"],
               ["对可打印 base64 字符取最低位", "按 8 位重组成字节", "检查是否得到 ZIP/文本"],
               "属于隐写技巧，需要知道载体规则。"),
    _technique("tar-slip", "Tar 路径穿越（tar slip）", ["tar", "路径穿越", "../"],
               ["检查成员名是否含 .. 或绝对路径", "拒绝写出目标目录", "只列成员不解压"],
               "解压前必须做路径白名单。"),
    _technique("macho-header", "Mach-O 头识别", ["macho", "cafebabe", "mach"],
               ["读 magic/cputype/filetype", "区分 32/64 位", "解析 load commands（需工具）"],
               "本工具只做头部基础解析。"),
    _technique("strings-utf16", "UTF-16 字符串提取", ["utf16", "宽字符", "strings"],
               ["按 ASCII 与 UTF-16LE 两路扫描", "记录 offset", "按长度/可读性过滤"],
               "Windows 二进制里常见宽字符串。"),
    _technique("archive-comment", "归档注释藏信息", ["archive", "comment", "注释"],
               ["读 ZIP 全局注释", "检查成员注释", "按 UTF-8/latin-1 尝试"],
               "注释常被忽略但可藏路径/口令提示。"),
    _technique("pe-imports", "PE 导入表分析", ["pe", "imports", "导入"],
               ["解析 Import Directory", "列出 DLL/函数", "导入少提示静态链接/加壳"],
               "导入表被破坏时只能部分解析。"),
    _technique("pdf-object-stream", "PDF 对象/流扫描", ["pdf", "obj", "stream", "对象"],
               ["统计 N 0 obj", "搜索 /Encrypt /JS /EmbeddedFile", "不执行任何动作"],
               "对象流压缩时需要专门解析器才能看内部。"),
)


def match_techniques(signals: Any) -> list[dict[str, Any]]:
    """按输入信号做小写子串匹配；命中数降序、id 字典序兜底，返回完整技巧 dict。"""

    try:
        if isinstance(signals, str):
            queries = [signals.lower()]
        else:
            queries = [str(item).lower() for item in (signals or []) if str(item or "").strip()]
        if not queries:
            return []
        matched: list[tuple[int, dict[str, Any]]] = []
        for technique in TECHNIQUES:
            hits: set[str] = set()
            for query in queries:
                for signal in technique["signals"]:
                    lowered = str(signal).lower()
                    if query and (query in lowered or lowered in query):
                        hits.add(query)
                        break
            if hits:
                matched.append((len(hits), technique))
        matched.sort(key=lambda item: (-item[0], item[1]["id"]))
        return [dict(item[1]) for item in matched]
    except Exception:  # noqa: BLE001
        return []


def seed_techniques(db_path: Any = None) -> dict[str, Any]:
    """把 TECHNIQUES 以 kind=technique 幂等写入 experag（未支持时降级，不阻塞）。"""

    db_text = str(db_path) if db_path is not None else ""
    try:
        from . import experag

        opener = getattr(experag, "open_experag", None)
        if not callable(opener):
            return {"ok": False, "recorded": 0, "db": db_text, "error": "experag-unavailable",
                    "note": "experag 未提供 open_experag；技巧库 seed 降级跳过"}
        library = opener(db_path)
        docs = [
            {
                "kind": "technique",
                "doc_id": f"tech-{technique['id']}",
                "title": f"{technique['name']}（{technique['id']}）",
                "text": "步骤：" + "；".join(technique["steps"]) + f"\n风险：{technique['risk']}\n备注：{technique['notes']}",
                "tags": ["technique"] + [str(item) for item in technique["signals"]],
                "ts": "",
            }
            for technique in TECHNIQUES
        ]
        recorded = 0
        upsert = getattr(library, "upsert_many", None)
        if callable(upsert):
            result = upsert(docs)
            if isinstance(result, dict):
                recorded = int(result.get("recorded", result.get("count", 0)) or 0)
            else:
                recorded = int(result or 0)
        elif hasattr(library, "index"):
            recorded = int(library.index(docs) or 0)
        db = str(getattr(library, "path", db_text) or db_text)
        try:
            library.close()
        except Exception:  # noqa: BLE001
            pass
        if recorded <= 0:
            return {
                "ok": False,
                "recorded": 0,
                "db": db,
                "error": "experag-no-technique-kind",
                "note": "experag 暂不支持 kind=technique（需 knowledge 同事加 KINDS/upsert_many）；seed 降级跳过，不阻塞",
            }
        return {"ok": True, "recorded": recorded, "db": db, "note": "技巧库已幂等写入"}
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, recorded=0, db=db_text,
                     note="experag 暂不可用；技巧库 seed 降级跳过，不影响取证功能")


# ===========================================================================
# 顶层编排与 CLI
# ===========================================================================


def _file_text_for_decode(path: str | Path, encoding: str) -> str | None:
    """把文本文件读成 str（供 analyze 调用 decode_auto）。"""

    try:
        data, _note = _read_limited(path)
        if encoding.startswith("utf-16"):
            return data.decode(encoding, errors="replace")
        if encoding == "utf-8-bom":
            return data.decode("utf-8-sig", errors="replace")
        if encoding == "latin-1":
            return data.decode("latin-1", errors="replace")
        if encoding in ("ascii", "utf-8"):
            return data.decode("utf-8", errors="replace")
        return None
    except Exception:  # noqa: BLE001
        return None


def analyze(path: Any = None, text: Any = None, *, deep: bool = False) -> dict[str, Any]:
    """顶层编排：detect →（文本）decode_auto → 技巧命中 → 下一步。"""

    try:
        if path is None and text is None:
            return _fail("missing-input", note="需要 path 或 text 参数")
        result: dict[str, Any]
        decoded: dict[str, Any] | None = None
        raw_data: bytes = b""
        if path is not None:
            result = detect_path(path)
            if not result.get("ok", False):
                return result
            try:
                raw_data, _note = _read_limited(path)
            except Exception:  # noqa: BLE001
                raw_data = b""
            text_source = _file_text_for_decode(path, str(result.get("encoding", "")))
            if text_source is not None and str(result.get("kind")) in ("text", "json", "xml", "utf16-text", "ps1", "java"):
                decoded = decode_auto(text_source)
                result["decode"] = decoded
                if decoded.get("ok") and decoded.get("chain"):
                    result["decoded_text"] = decoded.get("text", "")
        else:
            text_value = str(text)
            raw_data = text_value.encode("utf-8", errors="replace")
            result = analyze_bytes(raw_data, name="<text>")
            result["input_text"] = text_value[:PREVIEW]
            decoded = decode_auto(text_value)
            result["decode"] = decoded
            if decoded.get("ok") and decoded.get("chain"):
                result["decoded_text"] = decoded.get("text", "")

        signals: list[str] = [str(result.get("kind", ""))]
        signals.extend(str(item.get("signal", "")) for item in result.get("findings", []) if isinstance(item, dict))
        if decoded:
            signals.extend(str(item) for item in decoded.get("chain", []) or [])
        matched = match_techniques(signals)
        result["techniques"] = [item["id"] for item in matched[:10]]
        if deep:
            details: dict[str, Any] = {}
            kind = str(result.get("kind", ""))
            if kind in ("zip", "zip-doc", "tar", "gzip", "bz2", "xz"):
                details["archive"] = archive_info(raw_data)
            if kind in ("pe", "elf", "macho"):
                details["binary"] = bin_info(raw_data)
            if kind == "pyc":
                details["pyc"] = pyc_info(raw_data)
            if kind == "png":
                details["png"] = png_info(raw_data)
            if kind == "pdf":
                details["pdf"] = pdf_info(raw_data)
            result["details"] = details
        if not result.get("next"):
            result["next"] = _next_steps(str(result.get("kind", "")), result.get("findings", []), result.get("techniques", []))
        return result
    except Exception as exc:  # noqa: BLE001
        return _fail(exc)


def _selftest_png() -> bytes:
    """合成 PNG（IHDR + tEXt + IEND）。"""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", 3, 2, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"tEXt", b"Comment\x00selftest")
        + chunk(b"IEND", b"")
    )


def _selftest_jwt() -> str:
    """合成 JWT（alg=none，仅自检解码，不涉及认证）。"""

    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=")
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "selftest", "iss": "dah"}).encode()).rstrip(b"=")
    return header.decode() + "." + payload.decode() + "."


def _selftest_zip() -> bytes:
    """合成 zip（一个成员）。"""

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("hello.txt", "hello selftest")
    return stream.getvalue()


def _selftest() -> dict[str, Any]:
    """内置合成样本自检（不读外部文件；只写临时目录内的内存/临时文件）。"""

    checks: list[dict[str, Any]] = []

    def check(name: str, condition: Any, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(condition), "detail": detail})

    try:
        sample = b"flag{selftest_ok}"
        b64 = base64.b64encode(sample).decode("ascii")
        decoded_b64 = decode_once(b64, "base64")
        check("codec-base64", decoded_b64.get("text") == sample.decode("ascii"), f"text={decoded_b64.get('text')!r}")
        gz = gzip.compress(sample)
        wrapped = base64.b64encode(gz).decode("ascii")
        auto = decode_auto(wrapped)
        check("decode-auto-b64-gzip", auto.get("ok") and "flag{selftest_ok}" in str(auto.get("text")),
              f"chain={auto.get('chain')} score={auto.get('score')}")
        check("sniff-gzip", sniff(gz).get("kind") == "gzip")
        check("sniff-png", sniff(_selftest_png()).get("kind") == "png")
        check("entropy-high", shannon(bytes(range(256)) * 8) > 7.5)
        check("entropy-low", shannon(b"A" * 1024) < 1.0)
        check("strings-ascii", any(item["text"] == "HELLO" for item in extract_strings(b"\x00HELLO\x00")))
        check("hash-md5", hash_compute(b"abc").get("hashes", {}).get("md5") == "900150983cd24fb0d6963f7d28e17f72")
        check("hash-identify", "md5" in hash_identify("900150983cd24fb0d6963f7d28e17f72").get("candidates", []))
        token = _selftest_jwt()
        check("jwt-decode", jwt_decode(token).get("payload", {}).get("sub") == "selftest")
        zip_bytes = _selftest_zip()
        info = archive_info(zip_bytes)
        check("archive-info", info.get("ok") is True and info.get("count") == 1)
        check("techniques-count", len(TECHNIQUES) >= 34, f"{len(TECHNIQUES)} 条")
        check("techniques-match", bool(match_techniques(["base64", "gzip"])))
        import random

        rng = random.Random(20260101)
        fuzz_ok = True
        for _ in range(10):
            blob = bytes(rng.randrange(256) for _ in range(64))
            try:
                sniff(blob)
                analyze_bytes(blob)
                bin_info(blob)
                pyc_info(blob)
                png_info(blob)
                pdf_info(blob)
                extract_strings(blob)
                hash_identify(blob.hex())
                decode_auto(blob.decode("latin-1"))
            except Exception as exc:  # noqa: BLE001
                fuzz_ok = False
                checks.append({"name": "fuzz", "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
                break
        check("fuzz-10-random", fuzz_ok)
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": "selftest-exception", "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
    passed = sum(1 for item in checks if item["ok"])
    return {"ok": passed == len(checks), "passed": passed, "total": len(checks), "checks": checks}


def main(argv: list[str] | None = None) -> int:
    """CLI：``python -m dah.forensic <path>`` / ``--text ...`` / ``--json`` / ``--selftest``。"""

    import argparse

    parser = argparse.ArgumentParser(prog="dah.forensic", description="DAH 取证/解码内核（decode v1）")
    parser.add_argument("path", nargs="?", default="", help="要分析的文件路径")
    parser.add_argument("--text", default="", help="直接分析一段文本（与 path 二选一）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（默认中文摘要）")
    parser.add_argument("--deep", action="store_true", help="附加结构详情（archive/bin/pyc/png/pdf）")
    parser.add_argument("--selftest", action="store_true", help="运行内置合成样本自检（退出码 0=全过）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.selftest:
            result = _selftest()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ok"] else 1
        if not args.path and not args.text:
            parser.print_help()
            return 2
        result = analyze(args.path or None, args.text or None, deep=bool(args.deep))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"DAH[forensic] {'ok' if result.get('ok') else 'fail'}")
            if result.get("ok"):
                print(f"格式：{result.get('kind', 'unknown')}（{result.get('desc', '')}）")
                print(f"大小：{result.get('size', 0)} 字节；熵：{result.get('entropy', 0)}；编码：{result.get('encoding', '')}")
                print(f"sha256：{result.get('sha256', '')}")
                techniques = result.get("techniques") or []
                if techniques:
                    print(f"技巧：{', '.join(techniques[:5])}")
                for step in result.get("next") or []:
                    print(f"下一步：{step}")
                decoded = result.get("decode") or {}
                if decoded.get("ok") and decoded.get("chain"):
                    print(f"解码链：{' → '.join(decoded['chain'])}；结果：{decoded.get('text', '')[:120]}")
            else:
                print(f"错误：{result.get('error', '')}")
                print(f"提示：{result.get('note', '')}")
        return 0 if result.get("ok") else 1
    except KeyboardInterrupt:
        print("已中断")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"发生内部错误：{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())




