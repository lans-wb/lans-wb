"""dah/kit/docops.py — 文档家族：Word / Excel / PPT / PDF 读取，xlsx・docx 写入，md→html，表格互转。

全部 **纯 stdlib**（zipfile + xml.etree + zlib）：Office 文件本质是 zip+XML，PDF 文本流本质是
zlib + 内容流操作符。这样不依赖 python-docx/openpyxl/pptx，MCP 用哪个解释器都能跑。

诚实边界：PDF 只提**能解的**文本（CID 字体/扫描件明确报"不可提取"，不编内容）；
Excel 只读值与公式缓存（不算公式）；写 xlsx/docx 用最小 OOXML（Excel/Word 可正常打开）。
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
import zlib
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from . import result as R
from . import nlintake
from . import safety
from .spec import Spec, Sub

#: 读取上限（Office/PDF 常比文本大）
MAX_BYTES = 32 << 20

#: 单表/单文档最多返回的行数
MAX_ROWS = 200

#: 命名空间
NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}

SPEC = Spec(
    name="doc",
    subs=(
        Sub("docx", "读 Word：段落/表格/标题", "path?, max_paras?"),
        Sub("xlsx", "读 Excel：sheet/单元格/公式缓存值", "path?, sheet?, limit?"),
        Sub("pptx", "读 PPT：每页文本/备注", "path?"),
        Sub("pdf", "提取 PDF 文本（可解文本流）", "path?, pages?"),
        Sub("write-xlsx", "写 Excel（多 sheet/表头）", "path?, rows?, sheet?, columns?"),
        Sub("write-docx", "写 Word（标题/段落/表格）", "path?, title?, sections?"),
        Sub("md2html", "Markdown → HTML（内置子集）", "text?, path?, out?"),
        Sub("convert", "表格互转（csv/xlsx/json/md）", "path?, from?, to?, out?"),
    ),
    when="Word/Excel/PPT/PDF 读取与 xlsx/docx 生成、表格互转",
    args="sub?, path?, rows?, sheet?, out?, text?, columns?, sections?",
    # 示例必须**任何环境都能跑通**：原来读 data.xlsx（不存在的文件）会报"文件不存在"，
    # 模型照抄必然失败（第 62 轮实测）。改用 write-xlsx —— 不依赖已有文件。
    example='{"action":"doc","params":{"sub":"write-xlsx","path":"data/trash/demo.xlsx","rows":[["名称","数量"],["苹果",3]],"sheet":"Sheet1"}}',
    keywords={
        "markdown": 2,
        "转成html": 3,
        "转html": 3,
        "转成 html": 3,
        "转成csv": 3,
        "转成xlsx": 3,
        "转成excel": 3,
        "转成word": 3,
        "转成pdf": 3,
        "格式转换": 3,
        "互转": 3,
        "转换格式": 3,
        "word文档": 3, "docx": 3, "excel": 3, "xlsx": 3, "ppt": 3, "pptx": 3,
        "pdf文本": 3, "提取pdf": 3, "读excel": 3, "写excel": 3, "生成excel": 3,
        "幻灯片": 3, "markdown转html": 3, "md转html": 3, "文档转": 3, "表格转": 3,
        "word": 2, "word转": 2,
    },
    module=__name__,
    cost="medium",
    safety=("doc:read", "fs:write"),
    notes="纯 stdlib 读 OOXML；PDF 扫描件/CID 字体不可提取（诚实失败）",
)


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------
def _open_zip(path: Path) -> tuple[zipfile.ZipFile | None, str]:
    try:
        return zipfile.ZipFile(path), ""
    except zipfile.BadZipFile as exc:
        return None, f"不是有效的 OOXML/zip 文件：{exc}"
    except OSError as exc:
        return None, f"打不开文件：{exc}"


def _read_xml(archive: zipfile.ZipFile, name: str) -> ET.Element | None:
    try:
        raw = archive.read(name)
    except KeyError:
        return None
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        return None


def _resolve_doc(path: Any, params: dict[str, Any] | None = None) -> tuple[Path | None, str]:
    """解析文档路径（允许 32MB，比 resolve_read 默认宽）。"""
    text = str(path or "").strip()
    if not text:
        return None, "缺少 path（要读哪个文件？）"
    target, why = safety.resolve_read(text, params)
    if target is not None:
        return target, ""
    # resolve_read 可能因 8MB 上限拒绝；这里放宽到 32MB 再试
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = candidate.expanduser().resolve()
    if candidate.is_file() and candidate.stat().st_size <= MAX_BYTES:
        if safety.deny_reason(candidate):
            return None, safety.deny_reason(candidate)
        return candidate, ""
    return None, why


def _cell_column(ref: str) -> int:
    """A1 → 0（列索引）。"""
    letters = re.match(r"[A-Z]+", str(ref or "").upper())
    if not letters:
        return 0
    total = 0
    for char in letters.group(0):
        total = total * 26 + (ord(char) - 64)
    return max(0, total - 1)


# ---------------------------------------------------------------------------
# docx
# ---------------------------------------------------------------------------
def _docx(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    target, why = _resolve_doc(nlintake.path_or_task(params, task, "path", "file"), params)
    if target is None:
        return R.fail(why, next_='如 {"sub":"docx","path":"a.docx"}')
    archive, error = _open_zip(target)
    if archive is None:
        return R.fail(error, next_="确认是 .docx（不是 .doc 老格式或加密文件）")
    with archive:
        root = _read_xml(archive, "word/document.xml")
        if root is None:
            return R.fail("docx 里没有 word/document.xml", next_="确认是 Word 2007+ 的 .docx")
        paragraphs: list[str] = []
        tables: list[list[list[str]]] = []
        for element in root.iter():
            tag = element.tag.split("}")[-1]
            if tag == "p":
                text = "".join(node.text or "" for node in element.iter() if node.tag.endswith("}t"))
                if text.strip():
                    paragraphs.append(text.strip())
            elif tag == "tbl":
                rows: list[list[str]] = []
                for row in element:
                    if not row.tag.endswith("}tr"):
                        continue
                    cells: list[str] = []
                    for cell in row:
                        if not cell.tag.endswith("}tc"):
                            continue
                        cell_text = "".join(node.text or "" for node in cell.iter() if node.tag.endswith("}t"))
                        cells.append(cell_text.strip())
                    if cells:
                        rows.append(cells)
                if rows:
                    tables.append(rows)
    limit = safety.clamp_int(params.get("max_paras"), 20, minimum=1, maximum=MAX_ROWS)
    key = [f"{len(paragraphs)} 段 / {len(tables)} 张表"]
    key.extend(R.block("\n".join(paragraphs), limit=limit, width=175, mark=False))
    if len(paragraphs) > limit:
        key.append(f"…另有 {len(paragraphs) - limit} 段（加大 max_paras 或看 log）")
    for index, table in enumerate(tables[:2], 1):
        key.append(f"表 {index}：{len(table)} 行 × {max(len(row) for row in table)} 列")
        key.extend(R.table([f"c{col + 1}" for col in range(max(len(row) for row in table))],
                           table[:5], max_rows=5, max_col=18))
    return R.ok(f"{R.rel(target)}：{len(paragraphs)} 段、{len(tables)} 张表", key=key,
                data={"paragraphs": paragraphs[:limit], "tables": tables, "total_paragraphs": len(paragraphs)})


# ---------------------------------------------------------------------------
# xlsx
# ---------------------------------------------------------------------------
def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    root = _read_xml(archive, "xl/sharedStrings.xml")
    if root is None:
        return []
    values: list[str] = []
    for item in root:
        if not item.tag.endswith("}si"):
            continue
        values.append("".join(node.text or "" for node in item.iter() if node.tag.endswith("}t")))
    return values


def _sheet_targets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    """返回 [(sheet 名, zip 内路径)]。"""
    root = _read_xml(archive, "xl/workbook.xml")
    mapping: dict[str, str] = {}
    rels = _read_xml(archive, "xl/_rels/workbook.xml.rels")
    if rels is not None:
        for rel in rels:
            mapping[str(rel.get("Id"))] = str(rel.get("Target") or "")
    sheets: list[tuple[str, str]] = []
    if root is not None:
        for sheet in root.iter():
            if not sheet.tag.endswith("}sheet"):
                continue
            name = str(sheet.get("name") or f"Sheet{len(sheets) + 1}")
            rid = str(sheet.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id") or "")
            target = mapping.get(rid, "")
            if target and not target.startswith("xl/"):
                target = "xl/" + target.lstrip("/")
            if not target:
                target = f"xl/worksheets/sheet{len(sheets) + 1}.xml"
            sheets.append((name, target))
    if not sheets:
        sheets = [(f"Sheet{index + 1}", name) for index, name in
                  enumerate(sorted(n for n in archive.namelist() if n.startswith("xl/worksheets/sheet")))]
    return sheets


def _xlsx(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    target, why = _resolve_doc(nlintake.path_or_task(params, task, "path", "file"), params)
    if target is None:
        return R.fail(why, next_='如 {"sub":"xlsx","path":"a.xlsx"}')
    archive, error = _open_zip(target)
    if archive is None:
        return R.fail(error, next_="确认是 .xlsx（不是 .xls 或加密文件）")
    limit = safety.clamp_int(params.get("limit"), 30, minimum=1, maximum=MAX_ROWS)
    wanted = str(params.get("sheet") or "").strip()
    with archive:
        shared = _shared_strings(archive)
        sheets = _sheet_targets(archive)
        if not sheets:
            return R.fail("xlsx 里没有工作表", next_="确认文件是 Excel 2007+ 的 .xlsx")
        if wanted:
            sheets = [item for item in sheets if item[0].lower() == wanted.lower()] or sheets
        name, path = sheets[0]
        root = _read_xml(archive, path)
        if root is None:
            return R.fail(f"读不到工作表 {name}（{path}）", next_="换 sheet 参数看看别的表")
        rows: list[list[Any]] = []
        for row in root.iter():
            if not row.tag.endswith("}row"):
                continue
            values: dict[int, Any] = {}
            for cell in row:
                if not cell.tag.endswith("}c"):
                    continue
                ref = str(cell.get("r") or "")
                column = _cell_column(ref)
                kind = str(cell.get("t") or "")
                value_node = None
                for child in cell:
                    if child.tag.endswith("}v"):
                        value_node = child
                        break
                text = value_node.text if value_node is not None else None
                if kind == "s" and text is not None:
                    try:
                        text = shared[int(text)]
                    except (ValueError, IndexError):
                        text = text
                elif kind == "inlineStr":
                    text = "".join(node.text or "" for node in cell.iter() if node.tag.endswith("}t"))
                elif text is not None:
                    text = _coerce_number(text)
                if text is not None:
                    values[column] = text
            if values:
                width = max(values) + 1
                rows.append([values.get(index, "") for index in range(width)])
            if len(rows) >= limit + 1:
                break
    truncated = len(rows) > limit
    shown = rows[:limit]
    width = max((len(row) for row in shown), default=0)
    table = R.table([f"c{index + 1}" for index in range(width)], shown, max_rows=min(12, limit), max_col=20)
    key = [f"工作表：{name}（共 {len(sheets)} 张：{'、'.join(item[0] for item in sheets[:6])}）"]
    key.extend(table)
    if truncated:
        key.append(f"…已显示前 {limit} 行（加大 limit 看更多）")
    return R.ok(f"{R.rel(target)} [{name}]：{len(shown)} 行 × {width} 列", key=key,
                data={"sheet": name, "sheets": [item[0] for item in sheets], "rows": shown, "truncated": truncated})


def _coerce_number(text: str) -> Any:
    raw = str(text or "").strip()
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


# ---------------------------------------------------------------------------
# pptx
# ---------------------------------------------------------------------------
def _pptx(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    target, why = _resolve_doc(nlintake.path_or_task(params, task, "path", "file"), params)
    if target is None:
        return R.fail(why, next_='如 {"sub":"pptx","path":"a.pptx"}')
    archive, error = _open_zip(target)
    if archive is None:
        return R.fail(error, next_="确认是 .pptx")
    slides: list[dict[str, Any]] = []
    with archive:
        names = sorted(
            (name for name in archive.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", name)),
            key=lambda item: int(re.search(r"(\d+)", item.rsplit("/", 1)[-1]).group(1)),
        )
        if not names:
            # 区分"不是 pptx"与"是 pptx 但没页"：原来一律说「没有幻灯片」，
            # 用户拿一份 docx 或随便一个 zip 来会被误导成"我的文件是空的"（第 34 轮实测）
            has_presentation = "ppt/presentation.xml" in archive.namelist()
            if not has_presentation:
                return R.fail(
                    "这不是 PowerPoint 文件（包内缺 ppt/presentation.xml）",
                    next_='确认扩展名与实际格式；docx 用 sub=docx，xlsx 用 sub=xlsx',
                )
            return R.fail("pptx 里没有幻灯片", next_="确认是 PowerPoint 2007+ 的 .pptx")
        for index, name in enumerate(names, 1):
            root = _read_xml(archive, name)
            if root is None:
                continue
            texts = [node.text for node in root.iter() if node.tag.endswith("}t") and node.text]
            note = ""
            note_name = name.replace("slides/slide", "notesSlides/notesSlide")
            note_root = _read_xml(archive, note_name)
            if note_root is not None:
                note = " ".join(node.text for node in note_root.iter() if node.tag.endswith("}t") and node.text)
            slides.append({"index": index, "texts": [text.strip() for text in texts if text.strip()], "notes": note})
    key = [f"共 {len(slides)} 页"]
    for slide in slides[:12]:
        title = slide["texts"][0] if slide["texts"] else "（无文本）"
        key.append(f"{slide['index']}. {R.clip(title, 60)}（{len(slide['texts'])} 段文本）")
        for line in slide["texts"][1:4]:
            key.append(f"   · {R.clip(line, 90)}")
        if slide["notes"]:
            key.append(f"   备注：{R.clip(slide['notes'], 90)}")
    if len(slides) > 12:
        key.append(f"…另有 {len(slides) - 12} 页")
    return R.ok(f"{R.rel(target)}：{len(slides)} 页", key=key, data={"slides": slides})


# ---------------------------------------------------------------------------
# pdf
# ---------------------------------------------------------------------------
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "(": "(", ")": ")", "\\": "\\"}


def _pdf_unescape(raw: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and index + 1 < len(raw):
            nxt = raw[index + 1]
            if nxt in _ESCAPES:
                out.append(_ESCAPES[nxt])
                index += 2
                continue
            if nxt.isdigit():
                octal = raw[index + 1:index + 4]
                digits = ""
                for item in octal:
                    if item.isdigit():
                        digits += item
                    else:
                        break
                if digits:
                    out.append(chr(int(digits, 8) & 0xFF))
                    index += 1 + len(digits)
                    continue
            out.append(nxt)
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _pdf_text_from_stream(data: bytes) -> str:
    """从内容流里提文本：Tj / TJ / ' / " 操作符。"""
    text = data.decode("latin-1", errors="replace")
    pieces: list[str] = []
    for match in re.finditer(r"\((?:\\.|[^\\()])*\)|\[[^\]]*\]\s*TJ|T\*|Td|TD|ET", text):
        chunk = match.group(0)
        if chunk.startswith("("):
            pieces.append(_pdf_unescape(chunk[1:-1]))
        elif chunk.endswith("TJ"):
            for inner in re.finditer(r"\((?:\\.|[^\\()])*\)", chunk):
                pieces.append(_pdf_unescape(inner.group(0)[1:-1]))
        else:
            pieces.append("\n")
    joined = "".join(pieces)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _pdf(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    target, why = _resolve_doc(nlintake.path_or_task(params, task, "path", "file"), params)
    if target is None:
        return R.fail(why, next_='如 {"sub":"pdf","path":"a.pdf"}')
    data = target.read_bytes()
    if not data.startswith(b"%PDF"):
        return R.fail("不是 PDF（缺 %PDF 文件头）", next_="确认文件类型（decode sub=detect 可识别）")
    streams = list(re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S))
    texts: list[str] = []
    decoded = 0
    for match in streams:
        raw = match.group(1)
        chunk = None
        try:
            chunk = zlib.decompress(raw)
            decoded += 1
        except zlib.error:
            try:
                chunk = zlib.decompressobj().decompress(raw)
                decoded += 1
            except zlib.error:
                if b"Tj" in raw or b"TJ" in raw:
                    chunk = raw
        if chunk is None:
            continue
        if b"Tj" not in chunk and b"TJ" not in chunk:
            continue
        piece = _pdf_text_from_stream(chunk)
        if piece.strip():
            texts.append(piece)
    full = "\n\n".join(texts).strip()
    if not full:
        return R.fail(
            f"没能提取文本（{len(streams)} 个流，解压成功 {decoded} 个）",
            next_="可能是扫描件（图片型 PDF）或 CID 字体编码——需要 OCR，DAH 不做 OCR",
            key=["判定：扫描件/自定义编码，不是文本型 PDF"],
        )
    limit = safety.clamp_int(params.get("chars"), 3000, minimum=200, maximum=20000)
    clipped = full[:limit]
    key = [f"{len(texts)} 个文本流，共 {len(full)} 字符"]
    key.extend(R.block(clipped, limit=max(4, min(14, budget // 35)), width=175, mark=False))
    if len(full) > limit:
        key.append(f"…已截断到 {limit} 字符（加大 chars 看更多）")
    return R.ok(f"{R.rel(target)}：提取 {len(full)} 字符", key=key,
                data={"chars": len(full), "text": clipped, "streams": len(streams)})


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
CONTENT_TYPES_XLSX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

WORKBOOK_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""


def _xml_escape(text: Any) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _col_name(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _write_xlsx(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    rows = params.get("rows")
    if isinstance(rows, str) and rows.strip():
        try:
            rows = json.loads(rows)
        except ValueError as exc:
            return R.fail(f"rows 不是合法 JSON：{exc}", next_="rows 传 [[...]] 或 [{...}]")
    if not isinstance(rows, list) or not rows:
        return R.fail("write-xlsx 需要 rows（非空二维数组或对象数组）",
                      next_='如 {"sub":"write-xlsx","path":"out.xlsx","rows":[["姓名","分数"],["张三",90]]}')
    header = params.get("columns")
    matrix: list[list[Any]] = []
    if isinstance(rows[0], dict):
        columns = [str(item) for item in (header or list(rows[0].keys()))]
        matrix.append(columns)
        for row in rows:
            if isinstance(row, dict):
                matrix.append([row.get(column, "") for column in columns])
    else:
        for row in rows:
            if isinstance(row, (list, tuple)):
                matrix.append([item for item in row])
        if header:
            matrix.insert(0, [str(item) for item in header])
    if not matrix:
        return R.fail("rows 里没有有效行", next_="rows 用二维数组或对象数组")
    out = str(params.get("path") or params.get("out") or "").strip()
    if not out:
        return R.fail("write-xlsx 需要 path（输出文件）", next_='如 {"path":"out/report.xlsx"}')
    target, why = safety.resolve_write(out, params)
    if target is None:
        return R.fail(why, next_="写到允许根内（CWD/DATA_DIR/workspace）")
    sheet_name = str(params.get("sheet") or "Sheet1").strip()[:31] or "Sheet1"
    sheet_rows: list[str] = []
    for row_index, row in enumerate(matrix, 1):
        cells: list[str] = []
        for column_index, value in enumerate(row):
            ref = f"{_col_name(column_index)}{row_index}"
            if isinstance(value, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{1 if value else 0}</v></c>')
            elif isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            elif value is None:
                continue
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_xml_escape(value)}</t></is></c>')
        sheet_rows.append(f'<row r="{row_index}">' + "".join(cells) + "</row>")
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{_xml_escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", CONTENT_TYPES_XLSX)
            archive.writestr("_rels/.rels", ROOT_RELS)
            archive.writestr("xl/workbook.xml", workbook)
            archive.writestr("xl/_rels/workbook.xml.rels", WORKBOOK_RELS)
            archive.writestr("xl/worksheets/sheet1.xml", sheet)
    except OSError as exc:
        return R.fail(f"写 xlsx 失败：{exc}", next_="检查目录权限/文件是否被 Excel 占用")
    return R.ok(f"已写 {R.rel(target)}（{len(matrix)} 行 × {len(matrix[0])} 列，{R.size(target.stat().st_size)}）",
                key=[f"工作表：{sheet_name}", f"表头：{'、'.join(str(item) for item in matrix[0][:6])}"],
                data={"path": str(target), "rows": len(matrix), "sheet": sheet_name})


CONTENT_TYPES_DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""

DOCX_ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

#: document.xml 的关系：指向 styles.xml。
#: 为什么要有（第 34 轮）：正文里用了 `w:pStyle w:val="Title"/"Heading1"/"ListParagraph"`，
#: 但没有 styles.xml 时这些样式**根本不存在**——Word 会静默回退成正文样式，
#: 于是"标题"看起来和普通段落一样。文件能打开、却不符合预期，属于隐性降质。
DOCX_DOCUMENT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

#: 最小样式表：只定义写 docx 时用到的三个样式（标题/一级标题/列表段落）
DOCX_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/>
<w:pPr><w:jc w:val="center"/></w:pPr><w:rPr><w:b/><w:sz w:val="36"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>
<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="120"/></w:pPr><w:rPr><w:b/><w:sz w:val="28"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/>
<w:pPr><w:ind w:left="420"/></w:pPr></w:style>
</w:styles>"""

#: 段落标题可接受的键名（模型很自然会写 heading；只认 title 会导致整段静默丢失，见第 34 轮实测）
SECTION_HEADING_KEYS = ("title", "heading", "h", "name", "标题")
#: 段落正文可接受的键名
SECTION_BODY_KEYS = ("body", "text", "content", "paragraph", "正文", "内容")
#: 段落要点可接受的键名
SECTION_BULLET_KEYS = ("bullets", "items", "list", "points", "要点")


def _first_text(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    """按候选键名取第一个非空文本（`title`/`heading` 这类同义词都认）。"""
    for key in keys:
        value = mapping.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _first_list(mapping: dict[str, Any], keys: tuple[str, ...]) -> list[Any]:
    """按候选键名取第一个列表（`bullets`/`items` 这类同义词都认）。"""
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, (list, tuple)) and value:
            return list(value)
    return []


def _write_docx(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    out = str(params.get("path") or params.get("out") or "").strip()
    if not out:
        return R.fail("write-docx 需要 path（输出文件）", next_='如 {"path":"out/doc.docx"}')
    target, why = safety.resolve_write(out, params)
    if target is None:
        return R.fail(why, next_="写到允许根内")
    title = str(params.get("title") or "").strip()
    sections = params.get("sections")
    if isinstance(sections, str) and sections.strip():
        try:
            sections = json.loads(sections)
        except ValueError as exc:
            return R.fail(f"sections 不是合法 JSON：{exc}", next_="sections 传数组")
    paragraphs: list[tuple[str, str]] = []  # (kind, text)
    dropped: list[str] = []
    if title:
        paragraphs.append(("title", title))
    if params.get("text"):
        for line in str(params.get("text")).splitlines():
            if line.strip():
                paragraphs.append(("p", line.strip()))
    if isinstance(sections, list):
        for index, section in enumerate(sections, 1):
            if isinstance(section, dict):
                heading = _first_text(section, SECTION_HEADING_KEYS)
                if heading:
                    paragraphs.append(("h1", heading))
                before = len(paragraphs)
                body = _first_text(section, SECTION_BODY_KEYS)
                for line in body.splitlines():
                    if line.strip():
                        paragraphs.append(("p", line.strip()))
                bullets = _first_list(section, SECTION_BULLET_KEYS)
                for item in bullets:
                    paragraphs.append(("li", str(item)))
                if len(paragraphs) == before:
                    # 不认识的键名不能静默丢：模型写 `heading`/`content` 这类自然键名很常见，
                    # 静默丢弃会得到「3 段」的成功结果，但正文里没有内容（第 34 轮实测的缺陷）。
                    dropped.append(f"第 {index} 段没有任何可识别的内容键"
                                   f"（可用：标题 {'/'.join(SECTION_HEADING_KEYS[:2])}；"
                                   f"正文 {'/'.join(SECTION_BODY_KEYS[:3])}；要点 bullets）")
            elif str(section).strip():
                paragraphs.append(("p", str(section).strip()))
    if not paragraphs:
        if dropped:
            # 有 sections 但键名一个都没被识别：报错必须点明这件事，否则用户只会看到"没有内容"
            return R.fail("sections 里有内容，但键名都没被识别：" + "；".join(dropped),
                          next_='每段用 {"title" 或 "heading": …, "body" 或 "text": …}；'
                                "要点用 bullets")
        return R.fail("没有内容（给 title / text / sections 之一）", next_='如 {"title":"周报","sections":[{"title":"进展","body":"…"}]}')
    body: list[str] = []
    for kind, text in paragraphs:
        style = {"title": "Title", "h1": "Heading1", "li": "ListParagraph"}.get(kind)
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        if kind == "li":
            text = "• " + text
        body.append(f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>')
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body)}<w:sectPr/></w:body></w:document>"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", CONTENT_TYPES_DOCX)
            archive.writestr("_rels/.rels", DOCX_ROOT_RELS)
            archive.writestr("word/document.xml", document)
            # 带上 styles.xml：否则 document.xml 里引用的 Title/Heading1 样式不存在，
            # Word 会静默回退成正文样式（文件能打开，但标题不显粗不居中）。
            archive.writestr("word/styles.xml", DOCX_STYLES)
            archive.writestr("word/_rels/document.xml.rels", DOCX_DOCUMENT_RELS)
    except OSError as exc:
        return R.fail(f"写 docx 失败：{exc}", next_="检查目录权限/文件是否被 Word 占用")
    key = [f"标题：{title or '（无）'}"]
    key.extend(f"⚠ {item}" for item in dropped)  # 丢内容必须写在正文最显眼处
    return R.ok(f"已写 {R.rel(target)}（{len(paragraphs)} 段，{R.size(target.stat().st_size)}）",
                key=key,
                next_="sections 每段用 title/heading + body/text；要点用 bullets" if dropped else "",
                data={"path": str(target), "paragraphs": len(paragraphs), "dropped_sections": dropped})


# ---------------------------------------------------------------------------
# markdown → html
# ---------------------------------------------------------------------------
def _inline(text: str) -> str:
    escaped = _xml_escape(text)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)
    escaped = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', escaped)
    return escaped


def md2html(text: str) -> str:
    """Markdown 子集 → HTML（标题/列表/代码块/表格/引用/分割线/段落）。"""
    lines = str(text or "").replace("\r\n", "\n").split("\n")
    html: list[str] = []
    in_code = False
    code_buffer: list[str] = []
    list_buffer: list[str] = []
    table_buffer: list[list[str]] = []

    def flush_list() -> None:
        if list_buffer:
            html.append("<ul>")
            html.extend(f"<li>{_inline(item)}</li>" for item in list_buffer)
            html.append("</ul>")
            list_buffer.clear()

    def flush_table() -> None:
        if table_buffer:
            head, *rows = table_buffer
            html.append("<table>")
            html.append("<thead><tr>" + "".join(f"<th>{_inline(cell)}</th>" for cell in head) + "</tr></thead>")
            if rows:
                html.append("<tbody>")
                for row in rows:
                    html.append("<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in row) + "</tr>")
                html.append("</tbody>")
            html.append("</table>")
            table_buffer.clear()

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                html.append("<pre><code>" + _xml_escape("\n".join(code_buffer)) + "</code></pre>")
                code_buffer.clear()
                in_code = False
            else:
                flush_list()
                flush_table()
                in_code = True
            continue
        if in_code:
            code_buffer.append(line)
            continue
        if not stripped:
            flush_list()
            flush_table()
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
                continue
            table_buffer.append(cells)
            continue
        flush_table()
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            flush_list()
            level = len(heading.group(1))
            html.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            continue
        if re.fullmatch(r"(-{3,}|\*{3,})", stripped):
            flush_list()
            html.append("<hr>")
            continue
        item = re.match(r"^[-*+]\s+(.*)$", stripped) or re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if item:
            list_buffer.append(item.group(1))
            continue
        if stripped.startswith(">"):
            flush_list()
            html.append(f"<blockquote>{_inline(stripped.lstrip('> '))}</blockquote>")
            continue
        flush_list()
        html.append(f"<p>{_inline(stripped)}</p>")
    if in_code and code_buffer:
        html.append("<pre><code>" + _xml_escape("\n".join(code_buffer)) + "</code></pre>")
    flush_list()
    flush_table()
    return "\n".join(html) + "\n"


def _md2html(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text = str(params.get("text") or "").strip()
    if not text and params.get("path"):
        target, why = safety.resolve_read(params.get("path"), params)
        if target is None:
            return R.fail(why, next_="检查 path")
        text, _encoding, _cut = R.read_text(target)
    if not text:
        return R.fail("md2html 需要 text 或 path", next_='如 {"sub":"md2html","text":"# 标题\\n正文"}')
    rendered = md2html(text)
    key = [f"{len(text)} 字符 Markdown → {len(rendered)} 字符 HTML"]
    key.extend(R.block(rendered, limit=max(3, min(10, budget // 45)), width=175))
    out = str(params.get("out") or "").strip()
    if out:
        target, why = safety.resolve_write(out, params)
        if target is None:
            return R.fail(why, next_="写到允许根内")
        target.write_text(rendered, encoding="utf-8")
        return R.ok(f"HTML 已写入 {R.rel(target)}（{len(rendered)} 字符）", key=key, data={"out": str(target)})
    return R.ok("Markdown 已转 HTML", key=key, data={"html": rendered})


# ---------------------------------------------------------------------------
# 表格互转
# ---------------------------------------------------------------------------
def _convert(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    source = str(params.get("from") or "").strip().lower()
    target_format = str(params.get("to") or "").strip().lower()
    path = str(params.get("path") or params.get("file") or "").strip()
    if not target_format:
        return R.fail("convert 需要 to（目标格式：csv/xlsx/json/md）", next_='如 {"sub":"convert","path":"a.csv","to":"xlsx","out":"a.xlsx"}')
    if path and not source:
        source = Path(path).suffix.lstrip(".").lower()
    if not path:
        # 给了 text 却要"文件转换"是最常见的误用：直接指路到 md2html，别只说缺 path
        if str(params.get("text") or "").strip():
            return R.fail(
                "convert 是文件转换，不接受内联 text",
                next_='文本转 HTML 用 {"sub":"md2html","text":"# 标题\\n正文"}；'
                      "要落盘再传 out",
            )
        return R.fail("convert 需要 path（源文件）", next_='如 {"sub":"convert","path":"a.csv","to":"json"}')
    suffix = Path(path).suffix.lstrip(".").lower()
    if not source:
        source = suffix
    if source == "pdf":
        # PDF 没有"表格结构"可还原，只做文本抽取 → md/txt（要表格请先用别的工具转 CSV）
        result = _pdf(task, {"path": path, "chars": 20000}, budget)
        if not result.get("ok"):
            return result
        text = str((result.get("data") or {}).get("text") or "")
        if target_format not in ("md", "markdown", "txt", "text"):
            return R.fail(
                f"pdf 只能转成 md/txt（收到 to={target_format!r}）",
                next_="PDF 无版面结构，先转 md/txt，需要表格请拿原始 CSV/Excel",
            )
        out = str(params.get("out") or "").strip()
        if out:
            target_file, why = safety.resolve_write(out, params)
            if target_file is None:
                return R.fail(why, next_="写到允许根内")
            target_file.write_text(text, encoding="utf-8")
            return R.ok(f"pdf → {target_format} 已写入 {R.rel(target_file)}（{len(text)} 字符）",
                        data={"out": str(target_file), "chars": len(text)})
        return R.ok(f"pdf → {target_format}（{len(text)} 字符）",
                    key=R.block(text, limit=max(3, min(10, budget // 45)), width=175),
                    data={"content": text, "chars": len(text)})
    if source in ("csv", "txt"):
        target_file, why = safety.resolve_read(path, params)
        if target_file is None:
            return R.fail(why, next_="检查 path")
        text, _encoding, _cut = R.read_text(target_file)
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        columns = rows[0] if rows else []
        records = [dict(zip(columns, row)) for row in rows[1:]]
    elif source in ("xlsx", "xlsm"):
        result = _xlsx(task, {"path": path, "limit": MAX_ROWS}, budget)
        if not result.get("ok"):
            return result
        rows = result.get("data", {}).get("rows") or []
        columns = [f"c{index + 1}" for index in range(max((len(row) for row in rows), default=0))]
        records = [dict(zip(columns, row)) for row in rows]
    elif source == "json":
        target_file, why = safety.resolve_read(path, params)
        if target_file is None:
            return R.fail(why, next_="检查 path")
        text, _encoding, _cut = R.read_text(target_file)
        try:
            records = json.loads(text)
        except ValueError as exc:
            return R.fail(f"JSON 非法：{exc}", next_="先用 data(sub=validate) 校验")
        if isinstance(records, dict):
            records = [records]
        columns = list(records[0]) if records else []
    else:
        return R.fail(f"不支持的源格式 {source!r}", next_="from 用 csv/xlsx/json")
    if target_format in ("csv",):
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows([{column: row.get(column, "") for column in columns} for row in records])
        content = buffer.getvalue()
    elif target_format in ("json",):
        content = json.dumps(records, ensure_ascii=False, indent=2)
    elif target_format in ("md", "markdown"):
        content = "| " + " | ".join(columns) + " |\n| " + " | ".join("---" for _ in columns) + " |\n"
        content += "\n".join("| " + " | ".join(str(row.get(column, "")) for column in columns) + " |" for row in records[:100])
    elif target_format in ("xlsx",):
        out = str(params.get("out") or "").strip()
        if not out:
            return R.fail("转 xlsx 需要 out（输出文件）", next_='如 {"path":"a.csv","to":"xlsx","out":"out/a.xlsx"}')
        return _write_xlsx(task, {"rows": records, "columns": columns, "path": out}, budget)
    else:
        return R.fail(f"不支持的目标格式 {target_format!r}", next_="to 用 csv/xlsx/json/md")
    out = str(params.get("out") or "").strip()
    if out:
        target_file, why = safety.resolve_write(out, params)
        if target_file is None:
            return R.fail(why, next_="写到允许根内")
        target_file.write_text(content, encoding="utf-8")
        return R.ok(f"{source} → {target_format} 已写入 {R.rel(target_file)}（{len(records)} 行）",
                    data={"out": str(target_file), "rows": len(records)})
    return R.ok(f"{source} → {target_format}（{len(records)} 行）",
                key=R.block(content, limit=max(3, min(10, budget // 45)), width=175),
                data={"content": content, "rows": len(records)})


_SUB = {
    "docx": _docx,
    "xlsx": _xlsx,
    "pptx": _pptx,
    "pdf": _pdf,
    "write-xlsx": _write_xlsx,
    "write-docx": _write_docx,
    "md2html": _md2html,
    "convert": _convert,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """doc 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(f"doc 不支持 {sub}", next_="可用 sub：" + " ".join(_SUB))
    return handler(task, params or {}, budget)
