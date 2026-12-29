#!/usr/bin/env python3
"""DAH decode / 取证基准（契约 `data/decode_v1_contract.md` §5，owner: group-bench）。

做什么
------
内置 **≥30 个合成样本**（运行时现场构造，不读仓库外文件、不联网、不落任何外部数据），
逐个调用 `dah.forensic` 的冻结 API（契约 §1/§2），断言「该识别/该解码/该爆破出/该拒绝」是否成立，
并记录每次调用的 est_tokens 与耗时；最后给出 accuracy、tokens 分布、延迟分布与环境快照。

样本覆盖（对应 §5 与 Lead 的补充要求）
------------------------------------
每个文本 codec 往返 ≥1（base64/base64url/base32/base85/hex/url/html/rot13/atbash/caesar/morse/
binary/octal/unicode_escape/quoted_printable/a1z26/punycode/reverse）、4 种压缩（gzip/zlib/bz2/lzma）、
hexdump 回读、3 条多层链（base64(gzip(text))、gzip(base64(text))、hex(url(text))）、
凯撒爆破、单字节 XOR 爆破、JWT、手搓 PNG 尾随数据、ZIP 成员与嵌套、合成 PE 加壳启发式、
ELF/PDF 识别、pyc 版本、hash 识别/计算、熵高低、字符串提取，以及 ≥8 个坏输入（空/畸形/截断/随机字节）。

口径
----
- `tokens = est_tokens(紧凑 JSON 结果)`，即该次调用返回结构的体量；**单块文本与 budget 预算**由
  `tests/test_decode_toolgroup.py` 覆盖，本脚本不调用 toolgroup（避免顺带写 log）。
- `est_tokens(text) = cjk*1 + 非cjk/3.6`（与仓库其它 bench 同口径）。
- 每例 `hit` 是布尔断言结果；**崩溃**（调用抛异常）单列 `crashes`，不计入 hit。
- env 快照：dah 版本 + 被测模块文件 sha256 前 16 位 + 字节数 + 生成时间（照抄 `data/bench/` 已有脚本的做法）。

退出码
------
0 = accuracy ≥ 0.95 且 crashes == 0 且样本数 ≥ 30
1 = 不达标（stdout 列出未命中的样本与原因，不隐藏）
2 = `dah/forensic.py` 未就绪（模块缺失/导入失败）

用法
----
    python scripts/bench_forensic.py
"""

from __future__ import annotations

import base64
import binascii
import bz2
import gzip
import hashlib
import html as html_mod
import json
import lzma
import math
import os
import quopri
import random
import struct
import sys
import time
import urllib.parse
import zipfile
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BENCH_DIR = REPO_ROOT / "data" / "bench"
JSON_PATH = BENCH_DIR / "forensic.json"
STDOUT_PATH = BENCH_DIR / "forensic_stdout.txt"

MIN_SAMPLES = 30
ACCURACY_THRESHOLD = 0.95
CJK_START, CJK_END = "\u4e00", "\u9fff"
NON_CJK_CHARS_PER_TOKEN = 3.6

#: 硬约束：不往真实经验库写东西（契约 §5 / task-35）。
os.environ.setdefault("DAH_AUTOCAPTURE", "0")

PLAIN = "The quick brown fox jumps over 13 lazy dogs! flag{hello_world}"
PLAIN_CN = "你好，世界 flag{mixed_中文}"
FILLER = "abcdefghijklmnopqrstuvwxyz0123456789"


# ---------------------------------------------------------------------------
# 度量原语
# ---------------------------------------------------------------------------
def est_tokens(text: str) -> int:
    """契约同口径的 token 估算：cjk*1 + 非cjk/3.6。"""
    text = str(text or "")
    cjk = sum(1 for char in text if CJK_START <= char <= CJK_END)
    return int(round(cjk + (len(text) - cjk) / NON_CJK_CHARS_PER_TOKEN))


def compact_json(value: Any) -> str:
    """稳定、紧凑的 JSON（用于估算返回结构体量）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def percentile(values: list[float], ratio: float) -> float:
    """最近秩百分位；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def median(values: list[float]) -> float:
    """中位数；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(float(ordered[middle]), 1)
    return round((ordered[middle - 1] + ordered[middle]) / 2.0, 1)


def file_snapshot(path: Path) -> dict[str, Any]:
    """版本 + sha256 前 16 位 + 字节数（与 data/bench 其它脚本同做法）。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {"path": str(path), "exists": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "path": str(path),
        "exists": True,
        "size": len(raw),
        "sha256_16": hashlib.sha256(raw).hexdigest()[:16],
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime)),
    }


def normalise(text: Any) -> str:
    """去空白 + 小写，用于宽松包含比较（编解码器大小写/空格习惯不同）。"""
    return "".join(str(text or "").split()).lower()


def as_text(decoded: Any) -> str:
    """把 decode_once 的结果文本取出来（text 优先，其次 bytes 的 latin-1）。"""
    if not isinstance(decoded, dict):
        return ""
    text = decoded.get("text")
    if isinstance(text, str) and text:
        return text
    raw = decoded.get("bytes")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("latin-1", "replace")
    return ""


# ---------------------------------------------------------------------------
# 合成编码器（全部本地手写，不复用 dah.forensic → 保证往返测试是独立的）
# ---------------------------------------------------------------------------
MORSE = {
    "a": ".-", "b": "-...", "c": "-.-.", "d": "-..", "e": ".", "f": "..-.", "g": "--.",
    "h": "....", "i": "..", "j": ".---", "k": "-.-", "l": ".-..", "m": "--", "n": "-.",
    "o": "---", "p": ".--.", "q": "--.-", "r": ".-.", "s": "...", "t": "-", "u": "..-",
    "v": "...-", "w": ".--", "x": "-..-", "y": "-.--", "z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.",
}


def enc_morse(text: str) -> str:
    """字母 → 摩斯，字母间空格、单词间 `/`（契约 §2.3 支持的分词形式）。"""
    words = []
    for word in text.split():
        letters = []
        for char in word.lower():
            if char in MORSE:
                letters.append(MORSE[char])
        if letters:
            words.append(" ".join(letters))
    return " / ".join(words)


def enc_atbash(text: str) -> str:
    """atbash：a↔z 镜像。"""
    out = []
    for char in text:
        if "a" <= char <= "z":
            out.append(chr(ord("z") - (ord(char) - ord("a"))))
        elif "A" <= char <= "Z":
            out.append(chr(ord("Z") - (ord(char) - ord("A"))))
        else:
            out.append(char)
    return "".join(out)


def enc_caesar(text: str, shift: int) -> str:
    """凯撒位移（只移字母）。"""
    out = []
    for char in text:
        if char.isalpha() and char.isascii():
            base = ord("A") if char.isupper() else ord("a")
            out.append(chr((ord(char) - base + shift) % 26 + base))
        else:
            out.append(char)
    return "".join(out)


def enc_rot13(text: str) -> str:
    return enc_caesar(text, 13)


def enc_a1z26(text: str) -> str:
    """字母 → 序号（1..26），字母间 `-`、单词间 `/`。"""
    words = []
    for word in text.split():
        parts = [str(ord(char.lower()) - ord("a") + 1) for char in word if char.isascii() and char.isalpha()]
        if parts:
            words.append("-".join(parts))
    return " / ".join(words)


def enc_hexdump(data: bytes, width: int = 16) -> str:
    """经典 `00000000  41 42 ...  |AB...|` 十六进制转储（契约 §2.3 要能回读）。"""
    lines = []
    for offset in range(0, len(data), width):
        chunk = data[offset:offset + width]
        hex_part = " ".join(f"{byte:02x}" for byte in chunk)
        pad = " " * max(0, width * 3 - 1 - len(hex_part))
        ascii_part = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in chunk)
        lines.append(f"{offset:08x}  {hex_part}{pad}  |{ascii_part}|")
    return "\n".join(lines)


def enc_url(text: str) -> str:
    return urllib.parse.quote(text, safe="")


def enc_binary(data: bytes) -> str:
    return " ".join(format(byte, "08b") for byte in data)


def enc_octal(data: bytes) -> str:
    return " ".join(format(byte, "03o") for byte in data)


def enc_base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def enc_gzip_text(text: str) -> str:
    """gzip 字节按 latin-1 变成 str（契约 §2.3：解压类 codec 对 text 先 latin-1 回字节）。"""
    return gzip.compress(text.encode("utf-8"), mtime=0).decode("latin-1")


def enc_zlib_text(text: str) -> str:
    return zlib.compress(text.encode("utf-8")).decode("latin-1")


def enc_bz2_text(text: str) -> str:
    return bz2.compress(text.encode("utf-8")).decode("latin-1")


def enc_lzma_text(text: str) -> str:
    return lzma.compress(text.encode("utf-8")).decode("latin-1")


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def xor_bytes(data: bytes, key: int) -> bytes:
    return bytes(byte ^ key for byte in data)


def jwt_build(header: dict[str, Any], payload: dict[str, Any], signature: bytes = b"sig-bytes") -> str:
    """手搓 JWT：header.payload.signature（base64url，无 padding）。"""
    head = base64.urlsafe_b64encode(compact_json(header).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(compact_json(payload).encode()).decode().rstrip("=")
    sign = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    return f"{head}.{body}.{sign}"


def png_chunk(tag: bytes, payload: bytes) -> bytes:
    """PNG chunk：长度 + 类型 + 数据 + CRC32。"""
    return (struct.pack(">I", len(payload)) + tag + payload
            + struct.pack(">I", binascii.crc32(tag + payload) & 0xFFFFFFFF))


def build_png(width: int = 2, height: int = 2, *, trailing: bytes = b"") -> bytes:
    """手搓一张合法的最小 PNG（RGB8），可选尾随数据。"""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b""
    for row in range(height):
        raw += b"\x00" + bytes(((row * 40 + col * 17) % 256) for col in range(width * 3))
    png = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr)
           + png_chunk(b"IDAT", zlib.compress(raw)) + png_chunk(b"IEND", b""))
    return png + trailing


def build_zip(*, nested: bool = True, comment: bool = True) -> bytes:
    """手搓 zip：2 个普通成员 + 可选嵌套 zip 成员 + 可选注释。"""
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.txt", "hello zip\n")
        archive.writestr("dir/b.txt", FILLER + "\n")
        if nested:
            inner = BytesIO()
            with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as inner_archive:
                inner_archive.writestr("deep.txt", "nested payload\n")
            archive.writestr("inner.zip", inner.getvalue())
        if comment:
            archive.comment = b"synthetic comment"
    return buffer.getvalue()


def build_pe() -> bytes:
    """手搓一个**合成** PE32+：节名 UPX0/UPX1、可执行节高熵、导入表为空、入口落在最后节。

    目的：喂给 `bin_info` 的加壳启发式（契约 §2.6 的判定信号），不是可运行的 PE。
    """
    e_lfanew = 0x40
    dos = bytearray(64)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, e_lfanew)
    coff = struct.pack("<4sHHIIIHH", b"PE\x00\x00", 0x8664, 2, 0, 0, 0, 240, 0x0022)
    optional = bytearray(240)
    struct.pack_into("<H", optional, 0, 0x20B)        # Magic = PE32+
    struct.pack_into("<I", optional, 16, 0x4100)      # AddressOfEntryPoint → 落在最后一个节
    struct.pack_into("<Q", optional, 24, 0x140000000)  # ImageBase
    struct.pack_into("<I", optional, 32, 0x1000)      # SectionAlignment
    struct.pack_into("<I", optional, 36, 0x200)       # FileAlignment
    struct.pack_into("<I", optional, 56, 0x6000)      # SizeOfImage
    struct.pack_into("<I", optional, 60, 0x400)       # SizeOfHeaders
    struct.pack_into("<H", optional, 68, 3)           # Subsystem = console
    struct.pack_into("<I", optional, 108, 16)         # NumberOfRvaAndSizes
    # 16 个数据目录全 0 → 导入表为空（契约 §2.6：导入 DLL 数 < 8 是加壳信号）
    headers = bytes(dos) + coff + bytes(optional)   # 64 + 24 + 240 = 328
    section_headers_size = 40 * 2

    def section(name: bytes, vsize: int, virtual_address: int, rawsize: int,
                raw_pointer: int, characteristics: int) -> bytes:
        return struct.pack("<8sIIIIIIHHI", name, vsize, virtual_address, rawsize,
                           raw_pointer, 0, 0, 0, 0, characteristics)

    # 关键：节表必须**紧接** Optional Header（偏移 328），不能先 padding 再放表，
    # 否则解析器按 328 读到的全是 0（我第一版就踩了这个坑）。
    table = (section(b"UPX0", 0x3000, 0x1000, 0x200, 0x200, 0x60000020)
             + section(b"UPX1", 0x2000, 0x4000, 0x400, 0x400, 0xE0000020))
    head = (headers + table).ljust(0x200, b"\x00")           # SizeOfHeaders = 0x200
    raw0 = bytes([(index * 7 + 3) % 256 for index in range(0x200)])    # 节 0 数据 @0x200
    raw1 = bytes([(index * 13 + 5) % 256 for index in range(0x400)])   # 节 1 高熵数据 @0x400
    return head + raw0 + raw1


def build_elf() -> bytes:
    """最简 ELF64 头（只用于 magic/format 识别）。"""
    ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\x00" * 8
    return ident + struct.pack("<HHI", 2, 0x3E, 1) + b"\x00" * 64


def build_pyc() -> bytes:
    """CPython 3.12 pyc 头：magic(4) + flags(4) + mtime(4) + source_size(4)。"""
    return b"\xcb\x0d\x0d\x0a" + struct.pack("<I", 0) + struct.pack("<I", 0) + struct.pack("<I", 321) + b"\x00" * 32


def build_pdf() -> bytes:
    return (b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Count 0 >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n")


def deterministic_random(size: int, seed: int = 42) -> bytes:
    """确定性"随机"字节（不用 os.urandom，保证可复算）。"""
    return random.Random(seed).randbytes(size)


# ---------------------------------------------------------------------------
# 样本定义
# ---------------------------------------------------------------------------
def build_cases(forensic: Any) -> list[dict[str, Any]]:
    """构造全部样本：每例 {name, kind, expect, run}，run() -> (hit, got)。"""
    cases: list[dict[str, Any]] = []

    def add(name: str, kind: str, expect: str, run: Callable[[], tuple[bool, str]]) -> None:
        cases.append({"name": name, "kind": kind, "expect": expect, "run": run})

    # ---- 1. 每个文本 codec 往返各 1 ----------------------------------------
    text_codecs: list[tuple[str, str, str]] = [
        ("base64", b64(PLAIN), PLAIN),
        ("base64url", enc_base64url(PLAIN.encode()), PLAIN),
        ("base32", base64.b32encode(PLAIN.encode()).decode(), PLAIN),
        ("base85", base64.b85encode(PLAIN.encode()).decode(), PLAIN),
        ("hex", binascii.hexlify(PLAIN.encode()).decode(), PLAIN),
        ("url", enc_url(PLAIN), PLAIN),
        ("html", html_mod.escape(PLAIN), PLAIN),
        ("rot13", enc_rot13(PLAIN), PLAIN),
        ("atbash", enc_atbash(PLAIN), PLAIN),
        ("caesar", enc_caesar(PLAIN, 13), PLAIN),
        ("morse", enc_morse("hello world"), "hello world"),
        ("binary", enc_binary(b"AB"), "AB"),
        ("octal", enc_octal(b"AB"), "AB"),
        ("unicode_escape", PLAIN_CN.encode("unicode_escape").decode("ascii"), PLAIN_CN),
        ("quoted_printable", quopri.encodestring(PLAIN.encode()).decode("ascii"), PLAIN),
        ("a1z26", enc_a1z26("hello world"), "hello world"),
        ("reverse", PLAIN[::-1], PLAIN),
        ("hexdump", enc_hexdump(PLAIN.encode()), PLAIN),
    ]
    for codec, encoded, expected in text_codecs:
        def _roundtrip(codec: str = codec, encoded: str = encoded,
                       expected: str = expected) -> tuple[bool, str]:
            result = forensic.decode_once(encoded, codec)
            got = as_text(result)
            ok = bool(result.get("ok")) and normalise(expected) in normalise(got)
            return ok, f"ok={result.get('ok')} text[:60]={got[:60]!r}"
        add(f"codec-{codec}", "codec", f"decode_once({codec}) 还原出原文", _roundtrip)

    # ---- 2. 压缩类（bytes codec） -----------------------------------------
    for codec, encoded in (
        ("gzip", enc_gzip_text(PLAIN)),
        ("zlib", enc_zlib_text(PLAIN)),
        ("bz2", enc_bz2_text(PLAIN)),
        ("lzma", enc_lzma_text(PLAIN)),
    ):
        def _compress(codec: str = codec, encoded: str = encoded) -> tuple[bool, str]:
            result = forensic.decode_once(encoded, codec)
            got = as_text(result)
            ok = bool(result.get("ok")) and normalise(PLAIN) in normalise(got)
            return ok, f"ok={result.get('ok')} text[:60]={got[:60]!r}"
        add(f"compress-{codec}", "compression", f"decode_once({codec}) 解压出原文", _compress)

    # ---- 3. 多层链 ---------------------------------------------------------
    chain_b64_gzip = base64.b64encode(gzip.compress(PLAIN.encode(), mtime=0)).decode()
    chain_gzip_b64 = gzip.compress(base64.b64encode(PLAIN.encode()), mtime=0).decode("latin-1")
    chain_hex_url = binascii.hexlify(urllib.parse.quote(PLAIN, safe="").encode()).decode()
    for label, payload, expect_chain in (
        ("base64-gzip", chain_b64_gzip, ("base64", "gzip")),
        ("gzip-base64", chain_gzip_b64, ("gzip", "base64")),
        ("hex-url", chain_hex_url, ("hex", "url")),
    ):
        def _chain(payload: str = payload, expect_chain: tuple[str, ...] = expect_chain) -> tuple[bool, str]:
            result = forensic.decode_auto(payload)
            chain = [str(item) for item in (result.get("chain") or [])]
            text = str(result.get("text") or "")
            # 既要求"这些层都被用上"，也要求**顺序正确**（链顺序是契约 §2.2 的语义一部分）
            ordered = chain[:len(expect_chain)] == list(expect_chain)
            ok = (bool(result.get("ok"))
                  and normalise(PLAIN) in normalise(text)
                  and ordered)
            return ok, (f"chain={chain} 期望顺序={list(expect_chain)} 顺序正确={ordered} "
                        f"stop={result.get('stop')} score={result.get('score')}")
        add(f"chain-{label}", "chain", f"decode_auto 按顺序剥出 {' → '.join(expect_chain)} 并还原原文", _chain)

    # ---- 4. 爆破 -----------------------------------------------------------
    def _caesar() -> tuple[bool, str]:
        cipher = enc_caesar(PLAIN, 7)
        candidates = forensic.caesar_bruteforce(cipher, top=3)
        hit = any(int(item.get("shift", -1)) == 7 and normalise(PLAIN) in normalise(item.get("text"))
                  for item in candidates if isinstance(item, dict))
        return hit, f"top={[item.get('shift') for item in candidates if isinstance(item, dict)]}"
    add("bruteforce-caesar", "bruteforce", "caesar_bruteforce 在 top3 里找到 shift=7", _caesar)

    def _xor() -> tuple[bool, str]:
        plain = b"flag{single_byte_xor_ok} and some readable english text here"
        payload = xor_bytes(plain, 0x37)
        result = forensic.xor_bruteforce(payload, top=5)
        candidates = result.get("candidates") or []
        hit = any(int(item.get("key", -1)) == 0x37 for item in candidates if isinstance(item, dict))
        return (bool(result.get("ok")) and hit,
                f"keys={[item.get('key') for item in candidates if isinstance(item, dict)]}")
    add("bruteforce-xor", "bruteforce", "xor_bruteforce 找到 key=0x37", _xor)

    # ---- 5. 结构化格式 -----------------------------------------------------
    token = jwt_build({"alg": "HS256", "typ": "JWT"}, {"sub": "1234", "name": "张三", "role": "admin"})

    def _jwt() -> tuple[bool, str]:
        result = forensic.jwt_decode(token)
        header = result.get("header") or {}
        payload = result.get("payload") or {}
        ok = bool(result.get("ok")) and header.get("alg") == "HS256" and str(payload.get("sub")) == "1234"
        return ok, f"alg={header.get('alg')} sub={payload.get('sub')} sig_len={result.get('signature_len')}"
    add("jwt-hs256", "format", "jwt_decode 解出 header.alg=HS256 与 payload.sub=1234", _jwt)

    def _hash_identify(value: str, wanted: str) -> tuple[bool, str]:
        result = forensic.hash_identify(value)
        candidates = [str(item).lower() for item in (result.get("candidates") or [])]
        return (bool(result.get("ok")) and wanted in candidates,
                f"len={result.get('length')} candidates={candidates}")

    add("hash-md5", "hash", "hash_identify 把 32 位 hex 识别为 md5",
        lambda: _hash_identify(hashlib.md5(PLAIN.encode()).hexdigest(), "md5"))
    add("hash-sha1", "hash", "hash_identify 把 40 位 hex 识别为 sha1",
        lambda: _hash_identify(hashlib.sha1(PLAIN.encode()).hexdigest(), "sha1"))
    add("hash-sha256", "hash", "hash_identify 把 64 位 hex 识别为 sha256",
        lambda: _hash_identify(hashlib.sha256(PLAIN.encode()).hexdigest(), "sha256"))

    def _hash_compute() -> tuple[bool, str]:
        result = forensic.hash_compute(b"abc")
        hashes = result.get("hashes") or {}
        ok = (hashes.get("md5") == "900150983cd24fb0d6963f7d28e17f72"
              and hashes.get("sha256") == hashlib.sha256(b"abc").hexdigest())
        return bool(result.get("ok")) and ok, f"md5={hashes.get('md5')} keys={sorted(hashes)}"
    add("hash-compute", "hash", "hash_compute 输出正确的 md5/sha256", _hash_compute)

    def _pyc() -> tuple[bool, str]:
        result = forensic.pyc_info(build_pyc())
        ok = bool(result.get("ok")) and str(result.get("version", "")).startswith("3.12")
        return ok, f"version={result.get('version')} magic={result.get('magic')}"
    add("pyc-312", "binary", "pyc_info 读出 CPython 3.12", _pyc)

    def _png_trailing() -> tuple[bool, str]:
        payload = build_png(2, 2, trailing=build_zip(nested=False, comment=False))
        result = forensic.png_info(payload)
        ok = (bool(result.get("ok")) and result.get("width") == 2 and result.get("height") == 2
              and int(result.get("trailing_bytes") or 0) > 0
              and result.get("trailing_kind") == "zip")
        return ok, (f"{result.get('width')}x{result.get('height')} "
                    f"trailing={result.get('trailing_bytes')} kind={result.get('trailing_kind')}")
    add("png-trailing-zip", "image", "png_info 发现 PNG 后面藏着 zip", _png_trailing)

    def _png_plain() -> tuple[bool, str]:
        result = forensic.png_info(build_png(3, 4))
        ok = bool(result.get("ok")) and result.get("width") == 3 and int(result.get("trailing_bytes") or 0) == 0
        return ok, f"{result.get('width')}x{result.get('height')} trailing={result.get('trailing_bytes')}"
    add("png-clean", "image", "png_info 正常 3x4 无尾随", _png_plain)

    def _zip_info() -> tuple[bool, str]:
        result = forensic.archive_info(build_zip())
        names = [str(item.get("name")) for item in (result.get("members") or [])]
        ok = (bool(result.get("ok")) and result.get("format") == "zip"
              and int(result.get("count") or 0) >= 3
              and "inner.zip" in names
              and int(result.get("total_size") or 0) > 0)
        return ok, f"count={result.get('count')} members={names} total={result.get('total_size')}"
    add("zip-members", "archive", "archive_info 读出 3 个成员含嵌套 inner.zip", _zip_info)

    def _zip_nested() -> tuple[bool, str]:
        result = forensic.archive_info(build_zip())
        nested = result.get("nested") or []
        names = [str(item.get("name")) for item in nested if isinstance(item, dict)]
        return (bool(nested) and any("inner.zip" in name for name in names),
                f"nested={names}")
    add("zip-nested", "archive", "archive_info 标出嵌套归档 inner.zip", _zip_nested)

    def _pe() -> tuple[bool, str]:
        result = forensic.bin_info(build_pe())
        packed = result.get("packed") or {}
        ok = (bool(result.get("ok")) and result.get("format") == "pe"
              and bool(packed.get("likely"))
              and str(packed.get("packer") or "") == "upx")
        return ok, (f"format={result.get('format')} arch={result.get('arch')} "
                    f"packed={packed.get('likely')} packer={packed.get('packer')} "
                    f"reasons={(packed.get('reasons') or [])[:3]}")
    add("pe-upx-heuristic", "binary", "bin_info 判定合成 PE 疑似 UPX 加壳", _pe)

    def _elf() -> tuple[bool, str]:
        result = forensic.bin_info(build_elf())
        return bool(result.get("ok")) and result.get("format") == "elf", f"format={result.get('format')}"
    add("elf-detect", "binary", "bin_info 识别 ELF", _elf)

    def _pdf() -> tuple[bool, str]:
        result = forensic.pdf_info(build_pdf())
        ok = bool(result.get("ok")) and str(result.get("version", "")).startswith("1.4")
        return ok, f"version={result.get('version')} encrypted={result.get('encrypted')}"
    add("pdf-basic", "document", "pdf_info 读出 PDF 1.4 未加密", _pdf)

    # ---- 6. sniff / 熵 / 字符串 --------------------------------------------
    magic_samples: list[tuple[str, bytes, str]] = [
        ("zip", build_zip(nested=False, comment=False), "zip"),
        ("gzip", gzip.compress(b"payload", mtime=0), "gzip"),
        ("png", build_png(), "png"),
        ("pe", build_pe(), "pe"),
        ("elf", build_elf(), "elf"),
        ("pdf", build_pdf(), "pdf"),
    ]
    for label, payload, expected_kind in magic_samples:
        def _sniff(payload: bytes = payload, expected_kind: str = expected_kind) -> tuple[bool, str]:
            result = forensic.sniff(payload)
            kind = str(result.get("kind") or "")
            ok = bool(result.get("ok", True)) and kind == expected_kind
            return ok, f"kind={kind} ext={result.get('ext')} conf={result.get('confidence')}"
        add(f"sniff-{label}", "sniff", f"sniff 识别为 {expected_kind}", _sniff)

    def _sniff_text() -> tuple[bool, str]:
        result = forensic.sniff(PLAIN.encode())
        return str(result.get("kind")) in ("text", "utf16-text"), f"kind={result.get('kind')}"
    add("sniff-text", "sniff", "sniff 把普通英文识别为 text", _sniff_text)

    def _sniff_unknown() -> tuple[bool, str]:
        result = forensic.sniff(deterministic_random(64, seed=7))
        return str(result.get("kind")) == "unknown", f"kind={result.get('kind')}"
    add("sniff-unknown", "sniff", "sniff 把随机字节识别为 unknown", _sniff_unknown)

    def _entropy_high() -> tuple[bool, str]:
        value = forensic.shannon(deterministic_random(4096, seed=11))
        return float(value) >= 7.5, f"shannon={value:.3f}"
    add("entropy-high", "entropy", "随机 4KB 的 shannon ≥ 7.5", _entropy_high)

    def _entropy_low() -> tuple[bool, str]:
        value = forensic.shannon(b"A" * 4096)
        return float(value) <= 0.5, f"shannon={value:.3f}"
    add("entropy-low", "entropy", "重复字节的 shannon ≤ 0.5", _entropy_low)

    def _entropy_blocks() -> tuple[bool, str]:
        data = b"A" * 4096 + deterministic_random(4096, seed=13)
        result = forensic.block_entropy(data, block=4096)
        ok = (isinstance(result, dict) and "mean" in result
              and float(result.get("max") or 0) >= 7.0 and int(result.get("high_blocks") or 0) >= 1)
        return ok, f"mean={result.get('mean')} max={result.get('max')} high={result.get('high_blocks')}"
    add("entropy-blocks", "entropy", "block_entropy 能区分高熵块", _entropy_blocks)

    def _strings_ascii() -> tuple[bool, str]:
        data = b"\x00\x00hello-beautiful-world\x00\x00" + deterministic_random(32, seed=3) + b"\x00"
        found = forensic.extract_strings(data, min_len=4)
        values = [str(item.get("value") or item.get("text") or item.get("s") or "") for item in found]
        return any("hello-beautiful-world" in value for value in values), f"found={values[:4]}"
    add("strings-ascii", "strings", "extract_strings 提取 ASCII 串", _strings_ascii)

    def _analyze_bytes() -> tuple[bool, str]:
        result = forensic.analyze_bytes(build_zip(nested=False, comment=False), name="sample.zip")
        ok = (bool(result.get("ok")) and result.get("kind") == "zip"
              and isinstance(result.get("sha256"), str) and len(str(result["sha256"])) == 64
              and "entropy" in result and isinstance(result.get("techniques"), list))
        return ok, f"kind={result.get('kind')} entropy={result.get('entropy')} techs={result.get('techniques')}"
    add("analyze-bytes", "analyze", "analyze_bytes 汇总 kind/sha256/entropy/techniques", _analyze_bytes)

    def _decode_plain() -> tuple[bool, str]:
        result = forensic.decode_auto(PLAIN)
        ok = bool(result.get("ok")) and str(result.get("stop")) == "text-ok" and not (result.get("chain") or [])
        return ok, f"chain={result.get('chain')} stop={result.get('stop')}"
    add("decode-auto-plain", "chain", "decode_auto 对纯文本直接 text-ok（chain 为空）", _decode_plain)

    # ---- 7. 坏输入 / 异常样本（≥5，关键断言是"不崩溃 + 可读错误"） ----------
    def _bad_base64() -> tuple[bool, str]:
        # 用**长度/字母表都不合法**的输入（`@@AB` 实测报 Incorrect padding）；
        # 注意：契约 §4 允许「错 padding 修复」，所以不能用"含非法字符但可被忽略"的串
        # （如 "!!!!not base64!!!!" 里的字母会被过滤后成功解出，那是设计使然，不是缺陷）。
        result = forensic.decode_once("@@AB", "base64")
        return (not result.get("ok")) and bool(result.get("error") or result.get("note")), \
            f"ok={result.get('ok')} error={(result.get('error') or result.get('note') or '')[:60]!r}"
    add("bad-base64", "exception", "非法 base64（@@AB）返回 ok=False + 可读错误", _bad_base64)

    def _bad_gzip() -> tuple[bool, str]:
        # 破坏 CRC/长度校验（不是简单截断——截断只让解压得到 0~1 字节，实现会宽容返回 ok=True）
        good = gzip.compress(PLAIN.encode(), mtime=0)
        corrupted = (good[:-4] + b"\x00\x00\x00\x00").decode("latin-1")
        result = forensic.decode_once(corrupted, "gzip")
        return (not result.get("ok")) and bool(result.get("error") or result.get("note")), \
            f"ok={result.get('ok')} error={(result.get('error') or result.get('note') or '')[:60]!r}"
    add("bad-gzip-corrupt-crc", "exception", "CRC 被破坏的 gzip 返回 ok=False + 可读错误", _bad_gzip)

    def _lenient_gzip_truncated() -> tuple[bool, str]:
        """截断 gzip：实现是**宽容**的（解出 0~1 字节仍 ok=True），但必须如实说明，不能静默。"""
        truncated = gzip.compress(PLAIN.encode(), mtime=0)[:12].decode("latin-1")
        result = forensic.decode_once(truncated, "gzip")
        honest = bool(result.get("note") or result.get("error"))
        return honest, (f"ok={result.get('ok')} note={str(result.get('note') or result.get('error'))[:60]!r}")
    add("lenient-gzip-truncated", "exception",
        "截断 gzip 不崩溃且明确说明（ok=True 也必须带 note）", _lenient_gzip_truncated)

    def _bad_archive() -> tuple[bool, str]:
        result = forensic.archive_info(b"this is definitely not an archive")
        return (not result.get("ok")) and bool(result.get("error") or result.get("note")), \
            f"ok={result.get('ok')} error={(result.get('error') or result.get('note') or '')[:60]!r}"
    add("bad-archive", "exception", "非压缩包输入返回 ok=False + 可读错误", _bad_archive)

    def _bad_jwt() -> tuple[bool, str]:
        result = forensic.jwt_decode("not.a.jwt")
        return (not result.get("ok")) and bool(result.get("error") or result.get("note")), \
            f"ok={result.get('ok')} error={(result.get('error') or result.get('note') or '')[:60]!r}"
    add("bad-jwt", "exception", "非法 JWT 返回 ok=False + 可读错误", _bad_jwt)

    def _bad_empty_analyze() -> tuple[bool, str]:
        """空输入：实现返回 ok=True + kind=unknown + note「空输入」，这是**合理**的
        （"分析一个空文件"本身是成功的）。断言只要求：不崩溃、结构完整、如实说明。
        我第一版要求必须 ok=False，那是我写错了期望，不是实现的缺陷。"""
        result = forensic.analyze_bytes(b"")
        sane = isinstance(result, dict) and "ok" in result and "kind" in result
        honest = bool(result.get("note") or result.get("error"))
        return sane and honest, (f"ok={result.get('ok')} kind={result.get('kind')} "
                                 f"note={result.get('note')!r}")
    add("bad-empty-bytes", "exception", "空字节输入不崩溃、结构完整且如实说明", _bad_empty_analyze)

    def _bad_random_decode() -> tuple[bool, str]:
        result = forensic.decode_auto(deterministic_random(256, seed=17).decode("latin-1"))
        sane = isinstance(result, dict) and ("ok" in result) and ("stop" in result)
        no_fake_success = (not result.get("ok")) or bool(result.get("chain"))
        return sane and no_fake_success, f"ok={result.get('ok')} stop={result.get('stop')} chain={result.get('chain')}"
    add("bad-random-bytes", "exception", "随机字节 decode_auto 不崩溃、不假装解码成功", _bad_random_decode)

    def _bad_empty_text() -> tuple[bool, str]:
        result = forensic.decode_auto("")
        return isinstance(result, dict) and ("ok" in result), f"ok={result.get('ok')} stop={result.get('stop')}"
    add("bad-empty-text", "exception", "空文本 decode_auto 不崩溃", _bad_empty_text)

    def _bad_hash() -> tuple[bool, str]:
        result = forensic.hash_identify("zzzz-not-a-hash")
        sane = isinstance(result, dict) and ("ok" in result)
        no_fake = (not result.get("ok")) or not (result.get("candidates") or [])
        return sane and no_fake, f"ok={result.get('ok')} candidates={result.get('candidates')}"
    add("bad-hash", "exception", "非哈希字符串不乱给候选", _bad_hash)

    return cases


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
class Tee:
    """同时写 stdout 与内存（用于落盘 stdout 摘要）。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, message: str = "") -> None:
        print(message)
        self.lines.append(str(message))

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def env_snapshot() -> dict[str, Any]:
    """环境快照：版本 + 被测模块文件指纹 + 生成时间。"""
    import platform  # noqa: PLC0415 - 局部导入，便于模块缺失时也能打印信息

    snapshot: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "dah_version": "?",
        "forensic_module": file_snapshot(REPO_ROOT / "dah" / "forensic.py"),
        "toolgroup_module": file_snapshot(REPO_ROOT / "dah" / "toolgroup.py"),
        "git_head": "",
        "autocapture": os.environ.get("DAH_AUTOCAPTURE", ""),
    }
    try:
        import dah  # noqa: PLC0415

        snapshot["dah_version"] = str(getattr(dah, "__version__", "?"))
    except Exception as exc:  # noqa: BLE001
        snapshot["dah_version"] = f"import-error: {type(exc).__name__}"
    head = REPO_ROOT / ".git" / "HEAD"
    if head.is_file():
        try:
            snapshot["git_head"] = head.read_text(encoding="utf-8").strip()[:80]
        except OSError:
            snapshot["git_head"] = ""
    return snapshot


def run_case(case: dict[str, Any]) -> dict[str, Any]:
    """跑单个样本：记录 hit/耗时/tokens，崩溃单独标记。"""
    started = time.perf_counter()
    crashed = False
    error = ""
    hit = False
    got = ""
    try:
        hit, got = case["run"]()
    except Exception as exc:  # noqa: BLE001 - 契约要求函数不抛；抛了就是崩溃，要如实记录
        crashed = True
        error = f"{type(exc).__name__}: {exc}"
        hit = False
        got = f"CRASH {error}"
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "name": case["name"],
        "kind": case["kind"],
        "expect": case["expect"],
        "got": got,
        "ok": not crashed,
        "hit": bool(hit),
        "tokens": est_tokens(got),
        "ms": round(elapsed_ms, 3),
        "crashed": crashed,
        "error": error,
    }


def build_report() -> tuple[dict[str, Any] | None, int]:
    """执行全部样本；返回 (报告, 退出码)。模块未就绪返回 (None, 2)。"""
    try:
        from dah import forensic  # noqa: PLC0415 - 契约要求：缺失时优雅退出
    except Exception as exc:  # noqa: BLE001
        print(f"[bench_forensic] 模块未就绪：dah/forensic.py 不可用"
              f"（{type(exc).__name__}: {exc}）")
        print("[bench_forensic] 等 forensic-gen 实现后再跑；本脚本不改 dah/ 下任何文件。")
        return None, 2

    cases = build_cases(forensic)
    results = [run_case(case) for case in cases]

    hits = sum(1 for row in results if row["hit"])
    crashes = [row for row in results if row["crashed"]]
    total = len(results)
    accuracy = round(hits / total, 4) if total else 0.0
    tokens = [float(row["tokens"]) for row in results]
    latencies = [float(row["ms"]) for row in results]
    kinds: dict[str, int] = {}
    for row in results:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "env": env_snapshot(),
        "thresholds": {"min_samples": MIN_SAMPLES, "accuracy": ACCURACY_THRESHOLD},
        "summary": {
            "samples": total,
            "hits": hits,
            "accuracy": accuracy,
            "crashes": len(crashes),
            "crash_names": [row["name"] for row in crashes],
            "kinds": dict(sorted(kinds.items())),
            "tokens_median": median(tokens),
            "tokens_p95": percentile(tokens, 0.95),
            "tokens_max": max(tokens) if tokens else 0,
            "tokens_total": int(sum(tokens)),
            "latency_p50_ms": percentile(latencies, 0.5),
            "latency_p95_ms": percentile(latencies, 0.95),
            "latency_max_ms": round(max(latencies), 3) if latencies else 0.0,
            "latency_total_ms": round(sum(latencies), 1),
        },
        "cases": results,
        "misses": [
            {"name": row["name"], "kind": row["kind"], "expect": row["expect"],
             "got": row["got"], "crashed": row["crashed"]}
            for row in results if not row["hit"]
        ],
    }
    exit_code = 0
    if total < MIN_SAMPLES or accuracy < ACCURACY_THRESHOLD or crashes:
        exit_code = 1
    return report, exit_code


def render(report: dict[str, Any], exit_code: int) -> str:
    """终端摘要（同时落盘 forensic_stdout.txt）。"""
    summary = report["summary"]
    env = report["env"]
    lines = [
        "=" * 78,
        "DAH decode / 取证基准（forensic v1）",
        "=" * 78,
        f"版本：dah {env['dah_version']} ｜ Python {env['python']} ｜ {env['platform']}",
        f"被测模块：{env['forensic_module'].get('path')} "
        f"{env['forensic_module'].get('size')}B / sha256[:16]={env['forensic_module'].get('sha256_16')}",
        f"生成时间：{report['generated_at']} ｜ DAH_AUTOCAPTURE={env['autocapture']}",
        "",
        "按类别：",
    ]
    for kind, count in summary["kinds"].items():
        lines.append(f"  - {kind}: {count}")
    lines += [
        "",
        f"样本数：{summary['samples']}（要求 ≥{MIN_SAMPLES}）",
        f"命中：{summary['hits']}／{summary['samples']}  →  accuracy = {summary['accuracy']:.4f}"
        f"（门槛 {ACCURACY_THRESHOLD}）",
        f"崩溃：{summary['crashes']}" + (f" → {summary['crash_names']}" if summary['crashes'] else ""),
        f"tokens：中位 {summary['tokens_median']} ／ p95 {summary['tokens_p95']} ／ 最大 {summary['tokens_max']}"
        f" ／ 合计 {summary['tokens_total']}",
        f"延迟：p50 {summary['latency_p50_ms']}ms ／ p95 {summary['latency_p95_ms']}ms ／ "
        f"max {summary['latency_max_ms']}ms ／ 总 {summary['latency_total_ms']}ms",
        "",
    ]
    misses = report["misses"]
    if misses:
        lines.append(f"未命中 {len(misses)} 条（如实列出，不放宽阈值）：")
        for item in misses:
            lines.append(f"  ✗ [{item['kind']}] {item['name']}")
            lines.append(f"      期望：{item['expect']}")
            lines.append(f"      实际：{item['got']}")
        lines.append("")
    else:
        lines.append("全部样本命中 ✅")
        lines.append("")
    lines.append(f"退出码：{exit_code}"
                 + ("（达标）" if exit_code == 0 else "（未达标：见上面未命中项）"))
    # 单行定版摘要：便于文档/报告直接引用真实数字，不用手抄
    lines.append(
        f"定版摘要：samples={summary['samples']} accuracy={summary['accuracy']:.4f} "
        f"hits={summary['hits']} crashes={summary['crashes']} "
        f"tokens_median={summary['tokens_median']} tokens_p95={summary['tokens_p95']} "
        f"tokens_max={summary['tokens_max']} "
        f"latency_p50_ms={summary['latency_p50_ms']} latency_p95_ms={summary['latency_p95_ms']} "
        f"latency_max_ms={summary['latency_max_ms']} "
        f"forensic_sha16={env['forensic_module'].get('sha256_16')} exit={exit_code}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """入口：跑基准 → 打印摘要 → 落盘 JSON 与 stdout 摘要。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    report, exit_code = build_report()
    if report is None:
        return exit_code

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    JSON_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out = Tee()
    out(render(report, exit_code))
    sys.stdout.flush()
    STDOUT_PATH.write_text(out.text(), encoding="utf-8")
    print(f"\n[bench_forensic] JSON → {JSON_PATH}", file=sys.stderr)
    print(f"[bench_forensic] stdout → {STDOUT_PATH}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
