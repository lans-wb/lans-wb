#!/usr/bin/env python3
"""DAH v1.0 通用工具箱（31 action / 11 家族）基准。

目标
----
量化 `dah.kit` 的 11 个能力家族（file/text/data/net/sys/time/media/doc/store/report/flow）
在**真实调用**下的：ok 率、耗时分布、返回文本 token 分布、超预算数、崩溃数，并做 schema 审计。

两个关键口径（都按 Lead 的 task 要求）
------------------------------------
1. **自造夹具，独立于实现**：所有样本文件都在临时目录里手工拼出来（PNG/BMP/GIF/JPEG 用
   struct+zlib/固定字节常量、SQLite 用 sqlite3、ZIP 用 zipfile、DOCX/XLSX/PPTX 用 zipfile +
   自己写的 OOXML 部件、PDF 手工拼 xref+FlateDecode 文本流），**绝不调用 dah 自己的写入器**
   （否则等于拿实现验证实现）。跑完清理临时目录。
2. **token = 模型实际看到的单块文本**：优先走 `dah.toolgroup.dispatch()`（真实路径，含预算裁剪）；
   kit 尚未合并进 toolgroup 时，回退到 `dah.kit.call()` 并按 toolgroup 的单块格式**等价重建**文本，
   在产物里标 `via` 区分，不混淆两种来源。

退出码
------
0 = 11 个家族全部就绪 且 ok率 ≥ 0.90 且 崩溃 0 且 p95 ≤ 2000ms 且 tokens p95 ≤ 400
1 = 家族齐全但阈值未达标
2 = 家族未全部就绪（缺哪些会打印出来；此时不判阈值）

用法
----
    python scripts/bench_kit.py              # 打印每家族一行摘要 + 写 data/bench/kit.json
    python scripts/bench_kit.py --json       # 只打印 JSON（仍写文件）
    python scripts/bench_kit.py --budget 600 # 指定 budget_tokens（默认 600）
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BENCH_DIR = REPO_ROOT / "data" / "bench"
JSON_PATH = BENCH_DIR / "kit.json"
STDOUT_PATH = BENCH_DIR / "kit_stdout.txt"

# 阈值（Lead 指定，不许放宽）
OK_RATE_MIN = 0.90
P95_MS_MAX = 2000.0
TOKENS_P95_MAX = 400
DEFAULT_BUDGET = 600
SCHEMA_CHAR_BUDGET = 1400
SCHEMA_TOKEN_BUDGET = 400
EXPECTED_ACTIONS = 31
FAMILY_COUNT = 11

CJK_START, CJK_END = "\u4e00", "\u9fff"
NON_CJK_CHARS_PER_TOKEN = 3.6

#: 硬约束：不写真实经验库
os.environ.setdefault("DAH_AUTOCAPTURE", "0")

#: 家族模块短名 → top-level action 名（契约 §5 的命名表；注册表按 action 名登记）
MODULE_TO_ACTION: dict[str, str] = {
    "fsops": "file",
    "textops": "text",
    "dataops": "data",
    "netops": "net",
    "sysinfo": "sys",
    "timeops": "time",
    "mediaops": "media",
    "docops": "doc",
    "storeops": "store",
    "reportops": "report",
    "flowops": "flow",
}

#: 这些 (family, sub) 允许"策略性失败"，失败不计入分母（成功也算 pass）。
#: 理由写清楚，避免以后有人把真 bug 塞进来当"预期失败"。
#: 原则：只在**本机环境确实做不到**时保留豁免；能过的就挪回分母（不为好看留豁免）。
EXPECTED_FAIL: dict[tuple[str, str], str] = {
    ("media", "resize"): "缩放需要 Pillow；纯 stdlib 只做 PNG↔BMP 无损转换（实现如实提示）",
    ("media", "crop"): "裁剪需要 Pillow；纯 stdlib 路径如实提示需要 Pillow",
    ("media", "exif"): "夹具是合成 JPEG，没有 APP1 EXIF 段；允许诚实报「无 EXIF」",
}


# ---------------------------------------------------------------------------
# 度量原语
# ---------------------------------------------------------------------------
def est_tokens(text: str) -> int:
    """与 dah.toolgroup.est_tokens 同口径（优先用实现侧的，保证一致）。"""
    text = str(text or "")
    cjk = sum(1 for char in text if CJK_START <= char <= CJK_END)
    return round(cjk + (len(text) - cjk) / NON_CJK_CHARS_PER_TOKEN)


def percentile(values: list[float], ratio: float) -> float:
    """最近秩百分位；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 2)


def median(values: list[float]) -> float:
    """中位数；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(float(ordered[middle]), 2)
    return round((ordered[middle - 1] + ordered[middle]) / 2.0, 2)


def file_snapshot(path: Path) -> dict[str, Any]:
    """模块指纹：字节数 + sha256 前 16 位 + mtime（与 bench 其它脚本同做法）。"""
    import hashlib  # noqa: PLC0415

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


# ---------------------------------------------------------------------------
# 夹具生成器（全部手搓，不调用 dah 的任何写入器）
# ---------------------------------------------------------------------------
PNG_SIG = b"\x89PNG\r\n\x1a\n"

#: 1x1 baseline JPEG（公开的最小样本字节，base64 内嵌，运行期解码 → 不依赖外部文件）
JPEG_1X1_B64 = (
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIs"
    "IxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAA"
    "AAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)


def png_chunk(tag: bytes, payload: bytes) -> bytes:
    """PNG chunk：长度 + 类型 + 数据 + CRC32。"""
    return (struct.pack(">I", len(payload)) + tag + payload
            + struct.pack(">I", binascii.crc32(tag + payload) & 0xFFFFFFFF))


def build_png(width: int = 8, height: int = 6) -> bytes:
    """8bit RGB 真彩 PNG（每行 filter=0），宽高由 IHDR 声明。"""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b""
    for row in range(height):
        raw += b"\x00" + bytes((row * 30 + col * 11) % 256 for col in range(width * 3))
    return (PNG_SIG + png_chunk(b"IHDR", ihdr)
            + png_chunk(b"IDAT", zlib.compress(raw))
            + png_chunk(b"IEND", b""))


def build_bmp(width: int = 4, height: int = 3) -> bytes:
    """24bit 未压缩 BMP（行按 4 字节对齐、自底向上）。"""
    row_raw = width * 3
    row_padded = (row_raw + 3) // 4 * 4
    pixel_bytes = row_padded * height
    header = struct.pack("<2sIHHI", b"BM", 14 + 40 + pixel_bytes, 0, 0, 14 + 40)
    dib = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, pixel_bytes, 2835, 2835, 0, 0)
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            row += bytes(((x * 40) % 256, (y * 60) % 256, (x * y * 20) % 256))  # BGR 顺序
        row += b"\x00" * (row_padded - len(row))
        rows.append(bytes(row))
    return header + dib + b"".join(reversed(rows))  # BMP 自底向上


def build_gif(width: int = 1, height: int = 1) -> bytes:
    """最小合法 GIF89a（1x1，2 色全局色表，LZW 数据用已知可用字节序列）。"""
    header = b"GIF89a"
    lsd = struct.pack("<HHBBB", width, height, 0x80, 0, 0)      # GCT 存在, 2 色
    gct = b"\x00\x00\x00\xff\xff\xff"                            # 黑 / 白
    image = b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0)
    lzw = b"\x02" + b"\x02\x44\x01" + b"\x00"                    # min code size + 数据块 + 终止
    return header + lsd + gct + image + lzw + b"\x3b"


def build_jpeg() -> bytes:
    """1x1 baseline JPEG（固定字节常量解码，不读外部文件）。"""
    return base64.b64decode(JPEG_1X1_B64)


def build_pdf(text: str = "DAH kit bench sample") -> bytes:
    """单页 PDF：手工拼对象 + 正确的 xref 偏移 + FlateDecode 文本流。"""
    content = (f"BT /F1 14 Tf 40 160 Td ({text}) Tj ET").encode("ascii")
    compressed = zlib.compress(content)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 240] "
         b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"),
        (b"<< /Length " + str(len(compressed)).encode() + b" /Filter /FlateDecode >>\nstream\n"
         + compressed + b"\nendstream"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_start}\n%%EOF\n").encode()
    return bytes(out)


def build_sqlite(path: Path) -> None:
    """SQLite 库：建表 + 3 行数据（独立于 dah 实现）。"""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, score REAL)")
        connection.executemany("INSERT INTO users (id, name, score) VALUES (?, ?, ?)",
                               [(1, "alice", 91.5), (2, "bob", 78.0), (3, "carol", 85.25)])
        connection.commit()
    finally:
        connection.close()


def build_zip(path: Path) -> None:
    """ZIP：2 个文本成员 + 1 个目录项。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("readme.txt", "kit bench zip\n")
        archive.writestr("data/rows.csv", "id,name\n1,alice\n2,bob\n")


# --- OOXML：自己写部件（不用 docops 的写入器）--------------------------------
CONTENT_TYPES_DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

RELS_ROOT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

DOCUMENT_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:body><w:p><w:r><w:t>DAH kit bench docx sample</w:t></w:r></w:p>
<w:p><w:r><w:t>second paragraph</w:t></w:r></w:p></w:body></w:document>"""


def build_docx(path: Path) -> None:
    """最小 DOCX（zip + 三份 OOXML 部件）。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_DOCX)
        archive.writestr("_rels/.rels", RELS_ROOT)
        archive.writestr("word/document.xml", DOCUMENT_XML)


CONTENT_TYPES_XLSX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

WORKBOOK_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

WORKBOOK_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>"""

WORKBOOK_XML_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""

SHEET1_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>
<row r="1"><c r="A1" t="inlineStr"><is><t>name</t></is></c><c r="B1" t="inlineStr"><is><t>score</t></is></c></row>
<row r="2"><c r="A2" t="inlineStr"><is><t>alice</t></is></c><c r="B2"><v>91.5</v></c></row>
<row r="3"><c r="A3" t="inlineStr"><is><t>bob</t></is></c><c r="B3"><v>78</v></c></row>
</sheetData></worksheet>"""


def build_xlsx(path: Path) -> None:
    """最小 XLSX（zip + 四份 OOXML 部件，单元格用 inlineStr 免 sharedStrings）。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_XLSX)
        archive.writestr("_rels/.rels", WORKBOOK_RELS)
        archive.writestr("xl/workbook.xml", WORKBOOK_XML)
        archive.writestr("xl/_rels/workbook.xml.rels", WORKBOOK_XML_RELS)
        archive.writestr("xl/worksheets/sheet1.xml", SHEET1_XML)


CONTENT_TYPES_PPTX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
<Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>
</Types>"""

PRESENTATION_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
</Relationships>"""

PRESENTATION_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>"""

PRESENTATION_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>
</Relationships>"""

SLIDE1_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
 xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>DAH kit bench slide</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"""


def build_pptx(path: Path) -> None:
    """最小 PPTX（zip + 五份 OOXML 部件，1 张幻灯片）。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_PPTX)
        archive.writestr("_rels/.rels", PRESENTATION_RELS)
        archive.writestr("ppt/presentation.xml", PRESENTATION_XML)
        archive.writestr("ppt/_rels/presentation.xml.rels", PRESENTATION_RELS_XML)
        archive.writestr("ppt/slides/slide1.xml", SLIDE1_XML)


# --- 本地 HTTP 服务（只走 loopback，绝不打公网）-------------------------------
HTML_PAGE = """<html><head><title>kit bench</title></head><body>
<h1>DAH kit bench page</h1><p>hello from local http server</p>
<a href="/page2.html">second page</a> <a href="/data.json">data</a>
</body></html>"""


class _FixtureHandler(BaseHTTPRequestHandler):
    """最小 HTTP handler：GET/HEAD/POST 都支持（net 家族要测 post/head）。"""

    server_version = "KitBenchHTTP/1.0"

    ROUTES: dict[str, tuple[str, bytes]] = {
        "/": ("text/plain; charset=utf-8", b"hello kit bench\n"),
        "/page.html": ("text/html; charset=utf-8", HTML_PAGE.encode("utf-8")),
        "/page2.html": ("text/html; charset=utf-8", b"<html><body><p>page2</p></body></html>"),
        "/data.json": ("application/json", b'{"kit":"bench","n":3}'),
        "/file.bin": ("application/octet-stream", bytes(range(64))),
        # net search 的假上游：形状与 SearXNG /search?format=json 一致，
        # 让联网检索在基准里也是**离线、确定性**的（不打真实 Bing）。
        "/search": ("application/json; charset=utf-8", json.dumps({
            "results": [
                {"title": "SQLite WAL mode", "url": "https://sqlite.org/wal.html",
                 "content": "write-ahead logging concurrency", "engine": "bing"},
                {"title": "WAL mode 并发读", "url": "https://sqlite.org/wal.html?dup=1",
                 "content": "readers do not block", "engine": "mdn"},
                {"title": "unrelated noise", "url": "https://b23.tv/xyz",
                 "content": "video", "engine": "bing"},
            ],
        }, ensure_ascii=False).encode("utf-8")),
    }

    def _serve(self, *, with_body: bool) -> None:
        path = self.path.split("?", 1)[0]  # 去掉查询串再查路由（net search 会带 ?q=）
        content_type, body = self.ROUTES.get(
            path, ("text/plain; charset=utf-8", b"not found"))
        self.send_response(200 if path in self.ROUTES else 404)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - 标准库约定的方法名
        self._serve(with_body=True)

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(with_body=False)

    def do_POST(self) -> None:  # noqa: N802
        """回显请求体的大小与首部，便于 net.post 断言有响应。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
        except (ValueError, OSError):
            raw = b""
        body = json.dumps({"posted": len(raw), "echo": raw[:64].decode("utf-8", "replace")},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:  # 静音，别污染 stdout
        return


class LocalHTTPServer:
    """本地 loopback HTTP 服务（端口 0 自动分配），用完 close()。"""

    def __init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.port = int(self._server.server_address[1])
        self._thread.start()

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响测量结论
            pass


class Fixtures:
    """一套夹具路径（全部在临时目录内）。"""

    def __init__(self, root: Path, http: LocalHTTPServer) -> None:
        self.root = root
        self.http = http
        self.png = root / "sample.png"
        self.bmp = root / "sample.bmp"
        self.gif = root / "sample.gif"
        self.jpg = root / "sample.jpg"
        self.pdf = root / "sample.pdf"
        self.txt = root / "readme.txt"
        self.txt2 = root / "readme_v2.txt"
        self.csv = root / "rows.csv"
        self.tsv = root / "rows.tsv"
        self.json = root / "config.json"
        self.yaml = root / "config.yaml"
        self.toml = root / "config.toml"
        self.bin = root / "blob.bin"
        self.db = root / "sample.db"
        self.zip = root / "bundle.zip"
        self.docx = root / "sample.docx"
        self.xlsx = root / "sample.xlsx"
        self.pptx = root / "sample.pptx"
        self.out = root / "out"          # 写操作的输出目录

    def write_all(self) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        self.png.write_bytes(build_png())
        self.bmp.write_bytes(build_bmp())
        self.gif.write_bytes(build_gif())
        self.jpg.write_bytes(build_jpeg())
        self.pdf.write_bytes(build_pdf())
        self.txt.write_text(
            "# DAH kit bench\n"
            "line one: alpha beta gamma\n"
            "line two: contact alice@example.com\n"
            "line three: 中文一行用于字数统计\n"
            "https://example.com/page\n",
            encoding="utf-8")
        self.txt2.write_text(
            "# DAH kit bench\n"
            "line one: alpha beta delta\n"
            "line two: contact bob@example.com\n"
            "line three: 中文一行用于字数统计\n"
            "https://example.com/page\n",
            encoding="utf-8")
        self.csv.write_text("id,name,score\n1,alice,91.5\n2,bob,78\n3,carol,85.25\n", encoding="utf-8")
        self.tsv.write_text("id\tname\tscore\n1\talice\t91.5\n2\tbob\t78\n", encoding="utf-8")
        self.json.write_text(
            json.dumps({"name": "kit", "count": 3, "items": [{"id": 1}, {"id": 2}],
                        "nested": {"deep": {"value": 42}}}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        self.yaml.write_text("name: kit\ncount: 3\nitems:\n  - id: 1\n  - id: 2\n", encoding="utf-8")
        self.toml.write_text('name = "kit"\ncount = 3\n\n[owner]\nwho = "bench"\n', encoding="utf-8")
        self.bin.write_bytes(bytes((index * 37 + 11) % 256 for index in range(256)))
        build_sqlite(self.db)
        build_zip(self.zip)
        build_docx(self.docx)
        build_xlsx(self.xlsx)
        build_pptx(self.pptx)


# ---------------------------------------------------------------------------
# 调用参数表：family → sub → params
# 用 `{root}` `{http}` 占位符，运行期由 Fixtures 填充。
# ---------------------------------------------------------------------------
def fixture_params(f: Fixtures) -> dict[str, dict[str, Any]]:
    """返回 family → sub → params 的完整映射（覆盖契约 §5 的全部子命令）。"""
    root = f.root
    out = f.out
    http = f.http
    #: 写操作必须落在允许根内（safety.roots = params.workspace → CWD → DATA_DIR）。
    #: 夹具全在临时目录里，所以统一把 workspace 指到临时根 —— 这是**正确用法**，不是绕过。
    ws = str(root)
    return {
        "file": {
            "read": {"path": str(f.txt), "lines": 20},
            "write": {"path": str(out / "written.txt"), "content": "kit bench write\n",
                      "overwrite": True, "workspace": ws},
            "append": {"path": str(out / "appended.txt"), "content": "appended line\n",
                       "workspace": ws},
            "list": {"path": str(root)},
            "tree": {"path": str(root), "depth": 2},
            "glob": {"pattern": "*.txt", "path": str(root)},
            "search": {"query": "alpha", "path": str(root)},
            "stat": {"path": str(f.txt)},
            "hash": {"path": str(f.txt)},
            "copy": {"path": str(f.txt), "dest": str(out / "copied.txt"), "workspace": ws},
            "move": {"path": str(out / "copied.txt"), "dest": str(out / "moved.txt"),
                     "workspace": ws},
            "delete": {"path": str(out / "moved.txt"), "confirm": True, "workspace": ws},
            "mkdir": {"path": str(out / "newdir"), "workspace": ws},
            "replace": {"path": str(f.txt), "old": "alpha", "new": "ALPHA",
                        "dry_run": True, "workspace": ws},
            "zip": {"path": str(out), "dest": str(out / "packed.zip"), "workspace": ws},
            "compare": {"path": str(f.txt), "other": str(f.txt2)},
        },
        "text": {
            "stats": {"text": "第一行 alpha\n第二行 beta\n第三行 gamma\n"},
            "diff": {"text": "alpha beta gamma\nline two\n",
                     "text2": "alpha beta delta\nline two\n"},
            "regex": {"text": "alice@example.com bob@test.org", "pattern": r"[\w.]+@[\w.]+"},
            "replace": {"text": "alpha beta", "pattern": "alpha", "replacement": "ALPHA"},
            "extract": {"text": "see https://example.com/a mail alice@example.com",
                        "kinds": ["url", "email"]},
            "lines": {"text": "a\nb\nc\nd\n", "op": "head"},
            "wrap": {"text": "alpha beta gamma delta epsilon zeta eta theta", "op": "wrap",
                     "width": 20},
            "encode": {"text": "你好 kit", "format": "base64", "direction": "encode"},
            "template": {"text": "hello ${name}, you have ${n} items",
                         "vars": {"name": "kit", "n": "3"}},
            "table": {"text": "id,name\n1,alice\n2,bob\n", "to": "markdown"},
        },
        "data": {
            "json": {"file": str(f.json), "indent": 2},
            "csv": {"file": str(f.csv), "order": "score desc", "limit": 2},
            "yaml": {"file": str(f.yaml)},
            "toml": {"file": str(f.toml)},
            "sqlite": {"db": str(f.db), "sql": "SELECT id, name, score FROM users ORDER BY id",
                       "limit": 5},
            "convert": {"file": str(f.csv), "from": "csv", "to": "json"},
            "schema": {"file": str(f.json)},
            "validate": {"file": str(f.json), "kind": "json"},
            "query": {"rows": [{"a": 1, "b": 2}, {"a": 3, "b": 4}], "where": "a > 1"},
        },
        "net": {
            "get": {"url": http.url("/"), "timeout": 10},
            "post": {"url": http.url("/"), "json": {"hello": "kit"}},
            "head": {"url": http.url("/"), "timeout": 10},
            "download": {"url": http.url("/file.bin"), "out": str(out / "downloaded.bin"),
                         "workspace": ws},
            "html": {"url": http.url("/page.html")},
            "links": {"url": http.url("/page.html")},
            "api": {"urls": [http.url("/data.json")]},
            # 联网检索：上游指向本地假 SearXNG（apis=false → 不打真实 StackOverflow/GitHub），
            # 这样基准既不依赖网络，也不会烧 API 配额、拉动 Bing 限流
            "search": {"query": "sqlite wal mode concurrency", "limit": 3,
                       "endpoint": http.url("/search"), "apis": False},
        },
        "sys": {
            "info": {},
            "disk": {"path": str(root)},
            "mem": {},
            "proc": {"limit": 5},
            "port": {"limit": 5},
            "env": {"prefix": "PATH"},
            "which": {"names": ["python", "cmd"]},
            "exec": {"text": "python --version", "timeout": 20},
            "clip": {"op": "get"},
        },
        "time": {
            "now": {"tz": "UTC"},
            "parse": {"text": "2026-01-02 03:04:05"},
            "format": {"text": "2026-01-02T03:04:05", "fmt": "%Y/%m/%d"},
            "diff": {"from": "2026-01-01", "to": "2026-01-11"},
            "add": {"text": "2026-01-01", "days": 10},
            "cron": {"expr": "*/5 * * * *"},
            "range": {"from": "2026-01-01", "to": "2026-01-05"},
        },
        "media": {
            "info": {"path": str(f.png)},
            "exif": {"path": str(f.jpg)},
            "convert": {"path": str(f.bmp), "out": str(out / "converted.png"), "format": "png",
                        "workspace": ws},
            "resize": {"path": str(f.png), "out": str(out / "resized.png"),
                       "width": 4, "height": 3, "workspace": ws},
            "crop": {"path": str(f.png), "out": str(out / "cropped.png"),
                     "x": 0, "y": 0, "w": 4, "h": 3, "workspace": ws},
            "palette": {"path": str(f.png), "limit": 5},
            "chart": {"kind": "bar", "data": [["a", 3], ["b", 5], ["c", 2]],
                      "out": str(out / "chart.svg"), "title": "bench chart",
                      "workspace": ws},
            "hash": {"path": str(f.png)},
        },
        "doc": {
            "docx": {"path": str(f.docx)},
            "xlsx": {"path": str(f.xlsx)},
            "pptx": {"path": str(f.pptx)},
            "pdf": {"path": str(f.pdf)},
            "write-xlsx": {"path": str(out / "written.xlsx"), "workspace": ws,
                           "rows": [["name", "score"], ["alice", 91.5], ["bob", 78]]},
            "write-docx": {"path": str(out / "written.docx"), "workspace": ws,
                           "title": "DAH kit bench",
                           "sections": [{"title": "Summary", "body": "written by bench"}]},
            "md2html": {"text": "# Title\n\n- a\n- b\n"},
            "convert": {"path": str(f.pdf), "from": "pdf", "to": "txt"},
        },
        "store": {
            "get": {"key": "bench-key", "ns": "bench"},
            "set": {"key": "bench-key", "value": {"n": 1}, "ns": "bench", "ttl": 3600},
            "del": {"key": "bench-key", "ns": "bench"},
            "list": {"ns": "bench", "limit": 10},
            "queue": {"op": "push", "payload": {"job": 1}, "ns": "bench"},
            "counter": {"op": "incr", "name": "bench-counter", "ns": "bench", "delta": 1},
            "stats": {"ns": "bench"},
            "clear": {"ns": "bench", "confirm": True},
        },
        "report": {
            "render": {"template": "Hi ${name}, ${n} items", "vars": {"name": "kit", "n": "3"}},
            "table": {"rows": [["a", "1"], ["b", "2"]], "columns": ["k", "v"]},
            "report": {"title": "Bench Report",
                       "sections": [{"title": "Summary", "body": "all green"}]},
            "readme": {"name": "kit-bench", "description": "DAH kit 基准样例",
                       "usage": "python scripts/bench_kit.py"},
            "changelog": {"version": "1.0.0",
                          "entries": [{"type": "added", "text": "kit bench"},
                                      {"type": "fixed", "text": "docs"}]},
            "outline": {"title": "DAH kit", "headings": ["Intro", "Usage", "Limits"]},
        },
        "flow": {
            "plan": {"steps": [
                {"action": "calc", "params": {"expr": "1+1"}},
                {"action": "text", "params": {"sub": "stats", "text": "a b c"}},
            ]},
            "run": {"steps": [
                {"action": "calc", "params": {"expr": "2*3"}},
                {"action": "text", "params": {"sub": "stats", "text": "kit bench flow"}},
            ]},
            "batch": {"action": "calc", "items": [{"expr": "1+1"}, {"expr": "2+2"}]},
        },
    }


# ---------------------------------------------------------------------------
# schema 审计
# ---------------------------------------------------------------------------
def schema_audit(toolgroup: Any) -> dict[str, Any]:
    """2 工具 schema 的字符/est_token、enum 长度、每工具描述长度。"""
    try:
        specs = toolgroup.build_server().tool_specs()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    blob = json.dumps(specs, ensure_ascii=False)
    compact = json.dumps(specs, ensure_ascii=False, separators=(",", ":"))
    enum: list[str] = []
    try:
        enum = [str(item) for item in
                specs[0]["inputSchema"]["properties"]["action"].get("enum") or []]
    except Exception:  # noqa: BLE001
        enum = []
    per_tool = [
        {"name": str(spec.get("name", "")),
         "description_chars": len(str(spec.get("description") or "")),
         "chars": len(json.dumps(spec, ensure_ascii=False))}
        for spec in specs
    ]
    return {
        "ok": True,
        "tool_count": len(specs),
        "tool_names": [str(spec.get("name", "")) for spec in specs],
        "chars": len(blob),
        "est_tokens": est_tokens(blob),
        "compact_chars": len(compact),
        "compact_est_tokens": est_tokens(compact),
        "enum_length": len(enum),
        "enum": enum,
        "expected_actions": EXPECTED_ACTIONS,
        "enum_ok": len(enum) == EXPECTED_ACTIONS,
        "char_budget": SCHEMA_CHAR_BUDGET,
        "token_budget": SCHEMA_TOKEN_BUDGET,
        "chars_ok": len(blob) <= SCHEMA_CHAR_BUDGET,
        "tokens_ok": est_tokens(blob) <= SCHEMA_TOKEN_BUDGET,
        "per_tool": per_tool,
    }


# ---------------------------------------------------------------------------
# 调用
# ---------------------------------------------------------------------------
CRASH_MARKERS = ("内部异常", "实现 bug", "返回了非 dict")
PAYLOAD_KEYS = ("ok", "conclusion", "key", "evidence", "next", "data")


def looks_crashed(conclusion: str) -> bool:
    """识别 registry/dispatch 的异常兜底文案（handler 抛异常或返回形状非法）。"""
    text = str(conclusion or "")
    return any(marker in text for marker in CRASH_MARKERS)


def compose_text(action: str, payload: dict[str, Any], budget: int, latency_ms: float) -> str:
    """按 toolgroup 单块格式等价重建文本（kit 未合并进 toolgroup 时用）。"""
    head = f"DAH[{action}] {'ok' if payload.get('ok') else 'fail'} {latency_ms / 1000:.1f}s budget={budget}"
    lines = [head]
    conclusion = str(payload.get("conclusion") or "").strip()
    if conclusion:
        lines.append(f"结论：{conclusion}")
    key = [str(item) for item in (payload.get("key") or []) if str(item).strip()]
    if key:
        lines.append("关键：")
        lines.extend(f"· {item}" for item in key)
    evidence = [str(item) for item in (payload.get("evidence") or []) if str(item).strip()]
    if evidence:
        lines.append("证据：" + "；".join(evidence))
    next_line = str(payload.get("next") or "").strip()
    if next_line:
        lines.append(f"下一步：{next_line}")
    lines.append("log：（未落盘：kit.call 路径）")
    return "\n".join(lines)


def call_once(toolgroup: Any, kit: Any, integrated: bool, action: str,
              params: dict[str, Any], budget: int) -> dict[str, Any]:
    """调用一次并记录：ok/耗时/tokens/结论首 60 字/崩溃标记。"""
    started = time.perf_counter()
    payload: dict[str, Any] = {}
    error = ""
    try:
        if integrated:
            result = toolgroup.dispatch({"action": action, "params": params,
                                         "budget_tokens": budget})
            text = str(result.get("text") or "")
            latency_ms = (time.perf_counter() - started) * 1000.0
            # dispatch 的文本已含结论/关键/下一步；ok 从首行解析
            first = (text.splitlines() or [""])[0]
            ok = " ok " in f" {first} "
            conclusion = ""
            for line in text.splitlines():
                if line.startswith("结论："):
                    conclusion = line[len("结论："):].strip()
                    break
            tokens = est_tokens(text)
            return {
                "ok": bool(ok), "latency_ms": round(latency_ms, 2), "tokens": tokens,
                "conclusion": conclusion, "chars": len(text),
                "crashed": looks_crashed(conclusion), "via": "toolgroup.dispatch", "error": "",
            }
        payload = kit.call(action, "", params, budget)
    except Exception as exc:  # noqa: BLE001 - 任何异常都算崩溃，如实记录
        latency_ms = (time.perf_counter() - started) * 1000.0
        return {"ok": False, "latency_ms": round(latency_ms, 2), "tokens": 0, "chars": 0,
                "conclusion": "", "crashed": True, "via": "kit.call",
                "error": f"{type(exc).__name__}: {exc}"}
    latency_ms = (time.perf_counter() - started) * 1000.0
    text = compose_text(action, payload, budget, latency_ms)
    conclusion = str(payload.get("conclusion") or "").strip()
    shape_ok = all(key in payload for key in PAYLOAD_KEYS) and isinstance(payload.get("ok"), bool)
    return {
        "ok": bool(payload.get("ok")), "latency_ms": round(latency_ms, 2),
        "tokens": est_tokens(text), "chars": len(text),
        "conclusion": conclusion[:80],
        "crashed": looks_crashed(conclusion) or not shape_ok,
        "via": "kit.call(未并入 toolgroup：文本为等价重建)",
        "error": "" if shape_ok else "payload 形状不合法",
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def resolve_families(kit: Any) -> tuple[list[str], list[str], list[str]]:
    """返回 (已就绪 action 名, 缺失 action 名, 缺失模块名)。

    注意：REGISTRY 按 **action 名**（file/net/media…）登记，而 FAMILY_MODULES 是**模块短名**
    （fsops/netops/mediaops…），两者必须用 MODULE_TO_ACTION 映射，不能直接比。
    """
    expected_modules = [str(name) for name in getattr(kit, "FAMILY_MODULES", ())]
    registry = getattr(kit, "REGISTRY", None)
    present = list(getattr(registry, "specs", {}) or {})
    raw_missing = [str(item).split("（")[0].strip() for item in getattr(registry, "missing", [])]
    missing_modules = raw_missing or [m for m in expected_modules
                                      if MODULE_TO_ACTION.get(m) not in present]
    missing_actions = [MODULE_TO_ACTION.get(name, name) for name in missing_modules]
    missing_actions = [name for name in missing_actions if name not in present]
    return present, missing_actions, missing_modules


def integrated_with_toolgroup(toolgroup: Any) -> bool:
    """toolgroup 是否已经把 kit 家族并进 ACTIONS/HANDLERS。"""
    actions = tuple(getattr(toolgroup, "ACTIONS", ()) or ())
    handlers = getattr(toolgroup, "HANDLERS", {}) or {}
    return "file" in actions and "file" in handlers


def build_report(budget: int) -> tuple[dict[str, Any] | None, int]:
    """跑全部家族 × 子命令，返回 (报告, 退出码)。家族缺失返回 (报告, 2)。"""
    try:
        import dah  # noqa: PLC0415
        import dah.kit as kit  # noqa: PLC0415
        import dah.toolgroup as toolgroup  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        print(f"[bench_kit] 模块未就绪：{type(exc).__name__}: {exc}")
        return None, 2

    families, missing, missing_modules = resolve_families(kit)
    integrated = integrated_with_toolgroup(toolgroup)
    registry = getattr(kit, "REGISTRY", None)

    report: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "dah_version": str(getattr(dah, "__version__", "?")),
        "budget": budget,
        "integration": {
            "toolgroup_merged_kit": integrated,
            "via": "toolgroup.dispatch" if integrated else "kit.call + 等价重建文本",
            "note": "toolgroup 未合并 kit 时，token 是按 toolgroup 单块格式重建后的估算",
        },
        "env": {
            "toolgroup": file_snapshot(REPO_ROOT / "dah" / "toolgroup.py"),
            "kit_init": file_snapshot(REPO_ROOT / "dah" / "kit" / "__init__.py"),
            "kit_spec": file_snapshot(REPO_ROOT / "dah" / "kit" / "spec.py"),
            "families": {
                action: file_snapshot(REPO_ROOT / "dah" / "kit" / f"{module}.py")
                for module, action in MODULE_TO_ACTION.items()
            },
        },
        "schema": schema_audit(toolgroup),
        "families_expected": FAMILY_COUNT,
        "families_ready": sorted(families),
        "families_missing": missing,
        "families_missing_modules": missing_modules,
        "thresholds": {"ok_rate": OK_RATE_MIN, "crashes": 0,
                       "latency_p95_ms": P95_MS_MAX, "tokens_p95": TOKENS_P95_MAX},
        "calls": [],
        "by_family": {},
        "expected_fail": {f"{family}.{sub}": reason
                          for (family, sub), reason in EXPECTED_FAIL.items()},
    }

    if not families:
        report["summary"] = {
            "total_calls": 0, "ok": 0, "fail": 0, "ok_rate": 0.0,
            "crashes": 0, "over_budget": 0,
            "note": "没有任何家族落地（dah/kit/<family>.py 均未实现），无法测量",
        }
        return report, 2

    temp_root = Path(tempfile.mkdtemp(prefix="dah_bench_kit_"))
    http = LocalHTTPServer()
    try:
        fixtures = Fixtures(temp_root, http)
        fixtures.write_all()
        params_table = fixture_params(fixtures)
        calls: list[dict[str, Any]] = []
        for family in families:
            spec = registry.specs[family]
            family_params = params_table.get(family, {})
            # 前置准备：store.get 需要一个已存在的 key（不记录为被测调用）
            if family == "store":
                call_once(toolgroup, kit, integrated, "store",
                          {"sub": "set", "key": "bench-key", "value": {"primer": True},
                           "ns": "bench"}, budget)
            family_rows: list[dict[str, Any]] = []
            for sub in spec.sub_names:
                params = family_params.get(sub)
                if params is None:
                    params = {}
                    note = "bench 未提供该 sub 的参数（用空参）"
                else:
                    note = ""
                row = call_once(toolgroup, kit, integrated, family, dict(params, sub=sub), budget)
                row.update({
                    "family": family, "sub": sub,
                    "expected_fail": (family, sub) in EXPECTED_FAIL,
                    "params_keys": sorted(params),
                    "note": note,
                })
                calls.append(row)
                family_rows.append(row)
            report["by_family"][family] = summarize_family(family_rows)
    finally:
        http.close()
        shutil.rmtree(temp_root, ignore_errors=True)

    report["calls"] = calls
    report["summary"] = summarize_all(calls)
    exit_code = decide_exit(report, missing)
    return report, exit_code


def summarize_family(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """单家族聚合：子命令数/ok 数/耗时/tokens。"""
    tokens = [float(row["tokens"]) for row in rows]
    latencies = [float(row["latency_ms"]) for row in rows]
    return {
        "subs": len(rows),
        "ok": sum(1 for row in rows if row["ok"]),
        "fail": sum(1 for row in rows if not row["ok"]),
        "crashes": sum(1 for row in rows if row["crashed"]),
        "expected_fail": sum(1 for row in rows if row["expected_fail"]),
        "tokens_median": median(tokens),
        "tokens_max": max(tokens) if tokens else 0,
        "latency_p50_ms": percentile(latencies, 0.5),
        "sub_names": [row["sub"] for row in rows],
        "failed_subs": [row["sub"] for row in rows if not row["ok"]],
        # 真正的"问题"只算非预期失败；预期失败（缺 PIL/缺外部工具等）不算红
        "unexpected_failed": [row["sub"] for row in rows
                              if not row["ok"] and not row["expected_fail"]],
    }


def summarize_all(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """全局聚合：ok 率（排除预期失败）/ 崩溃 / 分位。"""
    total = len(calls)
    expected_fail_rows = [row for row in calls if row["expected_fail"]]
    scored = [row for row in calls if not row["expected_fail"]]
    ok_rows = [row for row in scored if row["ok"]]
    tokens = [float(row["tokens"]) for row in calls]
    latencies = [float(row["latency_ms"]) for row in calls]
    over_budget = [row for row in calls if row["tokens"] > (row.get("budget") or DEFAULT_BUDGET)]
    return {
        "total_calls": total,
        "scored_calls": len(scored),
        "expected_fail_calls": len(expected_fail_rows),
        "ok": len(ok_rows),
        "fail": len(scored) - len(ok_rows),
        "ok_rate": round(len(ok_rows) / len(scored), 4) if scored else 0.0,
        "crashes": sum(1 for row in calls if row["crashed"]),
        "crash_list": [f"{row['family']}.{row['sub']}" for row in calls if row["crashed"]],
        "tokens_median": median(tokens),
        "tokens_p95": percentile(tokens, 0.95),
        "tokens_max": max(tokens) if tokens else 0,
        "tokens_total": int(sum(tokens)),
        "latency_p50_ms": percentile(latencies, 0.5),
        "latency_p95_ms": percentile(latencies, 0.95),
        "latency_max_ms": round(max(latencies), 2) if latencies else 0.0,
        "over_budget": len(over_budget),
        "over_budget_list": [f"{row['family']}.{row['sub']}" for row in over_budget],
        "failed_list": [f"{row['family']}.{row['sub']}" for row in scored if not row["ok"]],
        "expected_fail_list": [f"{row['family']}.{row['sub']}" for row in expected_fail_rows],
    }


def decide_exit(report: dict[str, Any], missing: list[str]) -> int:
    """0=全绿；1=家族齐但阈值不过；2=家族未齐（不判阈值）。"""
    if missing:
        return 2
    summary = report["summary"]
    if summary["ok_rate"] < OK_RATE_MIN:
        return 1
    if summary["crashes"] > 0:
        return 1
    if summary["latency_p95_ms"] > P95_MS_MAX:
        return 1
    if summary["tokens_p95"] > TOKENS_P95_MAX:
        return 1
    if summary["over_budget"] > 0:
        return 1
    schema = report.get("schema") or {}
    if not schema.get("chars_ok") or not schema.get("tokens_ok") or not schema.get("enum_ok"):
        return 1
    return 0


def render_text(report: dict[str, Any], exit_code: int) -> str:
    """人类可读摘要（每家族一行）。"""
    schema = report.get("schema") or {}
    summary = report.get("summary") or {}
    lines = [
        "=" * 78,
        "DAH v1.0 Kit 基准（11 家族 / 31 action）",
        "=" * 78,
        f"版本：dah {report.get('dah_version')} ｜ budget={report.get('budget')} "
        f"｜ 生成时间 {report.get('generated_at')}",
        f"集成方式：{report.get('integration', {}).get('via')}",
        f"家族：就绪 {len(report.get('families_ready') or [])}/{FAMILY_COUNT}"
        + (f"　缺失：{', '.join(report.get('families_missing') or [])}"
           if report.get("families_missing") else "（全部就绪）"),
        "",
        "schema 审计：",
    ]
    if schema.get("ok"):
        lines += [
            f"  工具数 {schema.get('tool_count')}（{', '.join(schema.get('tool_names') or [])}）"
            f"　enum {schema.get('enum_length')}/{EXPECTED_ACTIONS}"
            f"{'✅' if schema.get('enum_ok') else '❌'}",
            f"  chars {schema.get('chars')}/{SCHEMA_CHAR_BUDGET}"
            f"{'✅' if schema.get('chars_ok') else '❌'}"
            f"　est_tokens {schema.get('est_tokens')}/{SCHEMA_TOKEN_BUDGET}"
            f"{'✅' if schema.get('tokens_ok') else '❌'}"
            f"（紧凑 {schema.get('compact_chars')} / {schema.get('compact_est_tokens')}）",
        ]
    else:
        lines.append(f"  ❌ schema 审计失败：{schema.get('error')}")
    lines.append("")

    if report.get("by_family"):
        lines.append("每家族一行（subs / ok / p50 / tokens 中位）：")
        for family, stat in report["by_family"].items():
            mark = "✅" if not stat["unexpected_failed"] else "❌"
            lines.append(
                f"  {mark} {family:<7} subs {stat['subs']:>2}　ok {stat['ok']:>2}/{stat['subs']:>2}"
                f"（预期失败 {stat['expected_fail']}）　p50 {stat['latency_p50_ms']:>7.1f}ms"
                f"　tokens 中位 {stat['tokens_median']:>5.1f} max {stat['tokens_max']:>4}"
                + (f"　未预期失败：{', '.join(stat['unexpected_failed'])}"
                   if stat["unexpected_failed"] else ""))
        lines.append("")

    lines += [
        "汇总：",
        f"  调用数 {summary.get('total_calls')}（计入分母 {summary.get('scored_calls')}，"
        f"预期失败 {summary.get('expected_fail_calls')}）",
        f"  ok 率 {summary.get('ok_rate'):.4f}（门槛 {OK_RATE_MIN}）"
        f"{'✅' if summary.get('ok_rate', 0) >= OK_RATE_MIN else '❌'}",
        f"  崩溃 {summary.get('crashes')}" + (f" → {summary.get('crash_list')}" if summary.get("crashes") else " ✅"),
        f"  耗时 p50 {summary.get('latency_p50_ms')}ms ／ p95 {summary.get('latency_p95_ms')}ms"
        f"（门槛 {P95_MS_MAX:.0f}）{'✅' if summary.get('latency_p95_ms', 0) <= P95_MS_MAX else '❌'}"
        f" ／ max {summary.get('latency_max_ms')}ms",
        f"  tokens 中位 {summary.get('tokens_median')} ／ p95 {summary.get('tokens_p95')}"
        f"（门槛 {TOKENS_P95_MAX}）{'✅' if summary.get('tokens_p95', 0) <= TOKENS_P95_MAX else '❌'}"
        f" ／ max {summary.get('tokens_max')} ／ 合计 {summary.get('tokens_total')}",
        f"  超 budget {summary.get('over_budget')} 条"
        + (f" → {summary.get('over_budget_list')}" if summary.get("over_budget") else " ✅"),
    ]
    if summary.get("failed_list"):
        lines.append(f"  失败明细（非预期）：{', '.join(summary['failed_list'])}")
    if summary.get("note"):
        lines.append(f"  ! {summary['note']}")
    lines += ["", f"退出码：{exit_code}"
              + {0: "（全部达标）", 1: "（家族齐但阈值未达标）", 2: "（家族未就绪，不判阈值）"}.get(exit_code, "")]
    lines.append(
        "定版摘要："
        f"families={len(report.get('families_ready') or [])}/{FAMILY_COUNT} "
        f"calls={summary.get('total_calls')} ok_rate={summary.get('ok_rate')} "
        f"crashes={summary.get('crashes')} tokens_median={summary.get('tokens_median')} "
        f"tokens_p95={summary.get('tokens_p95')} latency_p95_ms={summary.get('latency_p95_ms')} "
        f"schema_chars={schema.get('chars')} schema_tokens={schema.get('est_tokens')} "
        f"enum={schema.get('enum_length')} exit={exit_code}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """入口：跑基准 → 写 JSON + stdout → 打印摘要（--json 时只打 JSON）。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(
        prog="python scripts/bench_kit.py",
        description="DAH v1.0 Kit 基准（11 家族 × 全部子命令）",
    )
    parser.add_argument("--json", action="store_true", help="只打印 JSON（仍写文件）")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="budget_tokens（默认 600）")
    args = parser.parse_args(argv)

    report, exit_code = build_report(max(120, args.budget))
    if report is None:
        return exit_code

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    JSON_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    text = render_text(report, exit_code)
    STDOUT_PATH.write_text(text + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(text)
    print(f"\n[bench_kit] JSON → {JSON_PATH}", file=sys.stderr)
    print(f"[bench_kit] stdout → {STDOUT_PATH}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
