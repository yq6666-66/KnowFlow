"""Bounded local parsers. Each passage retains a location in the original file."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

MAX_UPLOAD = 16 * 1024 * 1024
MAX_PASSAGES = 10_000
MAX_CHARS = 2_000_000
EXTENSIONS = {".md", ".markdown", ".pdf", ".docx", ".xlsx", ".doc", ".xls"}


class ParseError(ValueError):
    """Only fixed, employee-safe error messages may be used here."""


_PRIVATE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk-|ghp_)[A-Za-z0-9_-]{24,}"
    r"|(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{6}(?:19|20)\d{9}[\dX](?!\d)"
    r"|[\w.+-]@[\w.-]{1,253}\.[A-Za-z]{2,}"
    r"|(?:姓名|设备序列号|设备标识|身份证号|登录密码|api[_ -]?key|access[_ -]?token)\s*[:：=]\s*\S+",
    re.IGNORECASE,
)


def check_sensitive(text: str) -> None:
    """Reject high-confidence patterns. This is not a substitute for redaction."""
    if _PRIVATE.search(text):
        raise ParseError("检测到疑似个人信息或凭证，已阻止入库。请上传脱敏副本。")


@dataclass(frozen=True)
class Passage:
    text: str
    locator: str
    requires_review: bool = False
    # Boundaries come from the parser, never reconstructed from a display label.
    scope_id: str = "version"
    scope_label: str = ""
    export_blocked: bool = False


def check_file(name: str, data: bytes) -> str:
    ext = Path(name).suffix.lower()
    if not name or len(name) > 180 or re.search(r'[\x00-\x1f\\/:*?"<>|]', name):
        raise ParseError("文件名不合法，请使用简短的原件名称。")
    check_sensitive(name)
    if ext not in EXTENSIONS:
        raise ParseError("支持 PDF、Word、Excel 或 Markdown 文件。")
    if not data or len(data) > MAX_UPLOAD:
        raise ParseError("文件为空或超过 16 MiB。")
    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise ParseError("PDF 文件签名不符。")
    if ext in {".xlsx", ".docx"} and not zipfile.is_zipfile(io.BytesIO(data)):
        raise ParseError("Office 文件损坏或已加密。")
    if ext in {".xls", ".doc"} and not data.startswith(
        bytes.fromhex("D0CF11E0A1B11AE1")
    ):
        raise ParseError("旧版 Office 文件签名不符。")
    if ext in {".md", ".markdown"} and b"\x00" in data:
        raise ParseError("请上传 UTF-8 编码的 Markdown 文本。")
    return ext


def _office_check(data: bytes, ext: str) -> None:
    from defusedxml.ElementTree import iterparse
    from openpyxl.utils.cell import range_boundaries

    with zipfile.ZipFile(io.BytesIO(data)) as package:
        names = package.namelist()
        target = "word/document.xml" if ext == ".docx" else "xl/workbook.xml"
        if target not in names or len(names) != len(set(names)):
            raise ParseError("Office 文件结构与扩展名不符。")
        if (
            len(names) > 2048
            or sum(i.file_size for i in package.infolist()) > 48 * 1024 * 1024
        ):
            raise ParseError("Office 解压体积或条目过多，请拆分后重试。")
        cells = 0
        for name in names:
            if re.search(
                r"vbaproject|activex/|embeddings/|externallinks/", name, re.IGNORECASE
            ):
                raise ParseError("文件含宏、嵌入对象或外部数据，请导出纯内容副本。")
            if not name.lower().endswith((".xml", ".rels")):
                continue
            with package.open(name) as part:
                for _, node in iterparse(part, events=("end",), forbid_dtd=True):
                    tag = node.tag.rsplit("}", 1)[-1]
                    if tag in {"t", "v", "f"} and node.text:
                        check_sensitive(node.text)
                    if tag in {"c", "tc"}:
                        cells += 1
                    if tag == "mergeCell" and ext == ".xlsx":
                        a, b, c, d = range_boundaries(node.get("ref"))
                        cells += (c - a + 1) * (d - b + 1)
                    if cells > 120_000:
                        raise ParseError("单元格数量超过处理上限，请拆分文件。")
                    if (
                        tag == "Relationship"
                        and node.get("TargetMode") == "External"
                        and not node.get("Type", "").endswith("/hyperlink")
                    ):
                        raise ParseError("文件依赖外部资源，请改用静态副本。")
                    node.clear()


def _markdown(data: bytes) -> Iterator[Passage]:
    try:
        lines = data.decode("utf-8-sig").splitlines()
    except UnicodeError:
        raise ParseError("Markdown 需要 UTF-8 编码。") from None
    path: list[str] = []
    section = "version"
    header = ""
    for line_no, line in enumerate(lines, 1):
        text = line.strip()
        check_sensitive(text)
        if not text:
            header = ""
            continue
        title = re.match(r"^(#{1,6})\s+(.+)", text)
        if title:
            path = path[: len(title[1]) - 1] + [title[2][:120]]
            section = f"section:{line_no}"
            header = ""
            continue
        loc = f"第 {line_no} 行"
        if "|" in text:
            if re.fullmatch(r"[\s|:-]+", text):
                continue
            if (
                line_no < len(lines)
                and re.fullmatch(r"[\s|:-]+", lines[line_no])
                and "-" in lines[line_no]
            ):
                header = text
                continue
            if header:
                text = header + "\n" + text
        else:
            header = ""
        yield Passage(
            text,
            " / ".join([*path, loc]),
            scope_id=section,
            scope_label=" / ".join(path),
        )


def _docx(data: bytes) -> Iterator[Passage]:
    from docx import Document
    from docx.table import Table

    document = Document(io.BytesIO(data))
    path: list[str] = []
    section = "version"
    para = table = 0
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            table += 1
            header = ""
            for row_no, row in enumerate(item.rows, 1):
                values = " | ".join(cell.text.strip() for cell in row.cells)
                if row_no == 1:
                    header = values
                if values.strip(" |"):
                    label = f"表 {table} 第 {row_no} 行"
                    yield Passage(
                        values if row_no == 1 else header + "\n" + values,
                        " / ".join([*path, label]),
                        scope_id=section,
                        scope_label=" / ".join(path),
                    )
            continue
        para += 1
        text = item.text.strip()
        if not text:
            continue
        heading = re.match(
            r"(?:heading|标题)\s*(\d)", item.style.name or "", re.IGNORECASE
        )
        if heading:
            path = path[: int(heading[1]) - 1] + [text[:120]]
            section = f"section:{para}"
        yield Passage(
            text,
            " / ".join([*path, f"第 {para} 段"]),
            scope_id=section,
            scope_label=" / ".join(path),
        )


def _xlsx(data: bytes) -> Iterator[Passage]:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    book = load_workbook(io.BytesIO(data), keep_links=False)
    cached = load_workbook(io.BytesIO(data), keep_links=False, data_only=True)
    try:
        for sheet_no, sheet in enumerate(book.worksheets, 1):
            if sheet.sheet_state != "visible":
                continue
            if sheet.max_column * sheet.max_row > 120_000:
                raise ParseError("工作表的行列范围过大，请删除空白区域后重试。")
            merged = {
                pos: (area.min_row, area.min_col)
                for area in sheet.merged_cells.ranges
                for pos in area.cells
            }
            hidden = {
                idx
                for col in sheet.column_dimensions.values()
                if col.hidden
                for idx in range(
                    max(1, col.min or 1), min(sheet.max_column, col.max or 1) + 1
                )
            }
            header = ""
            header_blocked = False
            for row_no, row in enumerate(sheet.rows, 1):
                if sheet.row_dimensions[row_no].hidden:
                    continue
                values = []
                sources = set()
                review = False
                formula = False
                for col, cell in enumerate(row, 1):
                    r, c = merged.get((row_no, col), (row_no, col))
                    if c in hidden or col in hidden or sheet.row_dimensions[r].hidden:
                        continue
                    source = sheet.cell(r, c)
                    value = source.value
                    if source.data_type == "f":
                        # A cached formula can reference another, unapproved sheet.
                        formula = True
                        result = cached[sheet.title].cell(r, c)
                        if result.value is None or result.data_type == "e":
                            value, review = "公式值待核实", True
                        else:
                            value = f"{result.value}（公式缓存）"
                    elif source.data_type == "e":
                        value, review = "单元格错误，待核实", True
                    if value is not None:
                        values.append(f"{get_column_letter(col)}{row_no}={value}")
                        sources.add((r, c))
                if not values:
                    continue
                text = " | ".join(values)
                # A title merged across the sheet is still just one cell.
                if not header and len(sources) > 1:
                    header = text
                    header_blocked = formula or review
                locator = (
                    f"{sheet.title}!A{row_no}:{get_column_letter(len(row))}{row_no}"
                )
                yield Passage(
                    header + "\n" + text if header and text != header else text,
                    locator,
                    review,
                    f"sheet:{sheet_no}",
                    sheet.title,
                    formula or header_blocked,
                )
    finally:
        book.close()
        cached.close()


def _ocr(data: bytes, index: int) -> str:
    exe = shutil.which("tesseract")
    if not exe:
        raise ParseError("扫描页需要本地 Tesseract 和 chi_sim 中文资源。")
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(data) as pdf:
        page = pdf[index]
        width, height = page.get_size()
        if width * height * 4 > 15_000_000 or max(width, height) > 8000:
            raise ParseError("扫描页尺寸超过识别上限。")
        image = page.render(scale=2).to_pil()
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
    local = Path(os.getenv("KF_MODELS", "models")).resolve() / "tessdata"
    # A relative data path also works with Windows builds lacking Unicode path support.
    cwd = local if (local / "chi_sim.traineddata").is_file() else None
    args = [exe, "stdin", "stdout", "-l", "chi_sim"]
    if cwd:
        args += ["--tessdata-dir", "."]
    try:
        result = subprocess.run(
            args,
            input=buffer.getvalue(),
            capture_output=True,
            timeout=35,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ParseError("扫描页识别超时，请降低扫描分辨率或按页拆分。") from None
    if result.returncode:
        raise ParseError("扫描页识别失败，请检查 Tesseract 的 chi_sim 中文资源。")
    return result.stdout.decode("utf-8").strip()


def _pdf_table_line(line: str) -> tuple[str, ...]:
    """Limit continuation to explicit columns, never free-form prose."""
    cells = tuple(s.strip() for s in line.strip().strip("|").split("|"))
    return cells if len(cells) >= 2 and all(cells) else ()


def _pdf(data: bytes) -> Iterator[Passage]:
    from pypdf import PdfReader

    pdf = PdfReader(io.BytesIO(data))
    if pdf.is_encrypted or len(pdf.pages) > 400:
        raise ParseError("不接受加密或超过 400 页的 PDF。")
    if "/OpenAction" in pdf.root_object and "/JavaScript" in str(
        pdf.root_object["/OpenAction"]
    ):
        raise ParseError("文件含主动脚本，请使用静态 PDF。")
    section = "version"
    label = ""
    heading = re.compile(
        r"(?m)^(?=第[一二三四五六七八九十百零〇两\d]{1,8}[章节](?:[ \t　：:]|$))"
    )
    previous_header = None
    for page_no, page in enumerate(pdf.pages, 1):
        carry, previous_header = previous_header, None
        content = (page.extract_text() or "").strip()
        scanned = not content and bool(page.get("/Resources"))
        if scanned:
            content = _ocr(data, page_no - 1)
        if content:
            if scanned:
                section, label = "version", ""
                yield Passage(content, f"第 {page_no} 页 · OCR 待核实", True)
                continue
            for index, body in enumerate(heading.split(content)):
                if not body.strip():
                    continue
                if heading.match(body):
                    section = f"section:{page_no}:{index}"
                    label = body.splitlines()[0][:120]
                lines = body.strip().splitlines()
                locator = f"第 {page_no} 页"
                if index == 0 and carry and not heading.match(body):
                    header, width, origin = carry
                    rows = [_pdf_table_line(line) for line in lines]
                    if all(
                        len(row) == width and re.fullmatch(r"\d+(?:\.\d+)?", row[-1])
                        for row in rows
                    ):
                        body = header + "\n" + body.strip()
                        locator += f" · 表头第 {origin} 页"
                        previous_header = carry
                if index:
                    previous_header = None
                # Only an explicit, unit-bearing header at the page boundary.
                cells = _pdf_table_line(lines[-1])
                if cells and re.search(r"[（(][^()（）]{1,30}[）)]$", cells[-1]):
                    previous_header = (lines[-1], len(cells), page_no)
                yield Passage(
                    body.strip(),
                    locator,
                    scope_id=section,
                    scope_label=label,
                )


def _legacy(data: bytes, ext: str) -> bytes:
    # Only enable conversion in an operator-provisioned, network-isolated worker.
    program = shutil.which("soffice")
    if not program or os.getenv("KNOWFLOW_LEGACY_OFFICE") != "1":
        raise ParseError(
            "旧版 Office 需要启用隔离的 LibreOffice 转换，或先另存为 DOCX / XLSX。"
        )
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        src = base / ("source" + ext)
        src.write_bytes(data)
        new_ext = ext + "x"
        profile = (base / "private").as_uri()
        result = subprocess.run(
            [
                program,
                "-env:UserInstallation=" + profile,
                "--headless",
                "--norestore",
                "--convert-to",
                new_ext[1:],
                "--outdir",
                directory,
                str(src),
            ],
            timeout=45,
            capture_output=True,
            cwd=directory,
            check=False,
        )
        dest = src.with_suffix(new_ext)
        if result.returncode or not dest.is_file() or dest.stat().st_size > MAX_UPLOAD:
            raise ParseError("旧版 Office 转换失败，请另存为新版后重试。")
        return dest.read_bytes()


def _split(text: str, limit: int = 340) -> Iterator[str]:
    while len(text) > limit:
        end = max(text.rfind(mark, limit // 2, limit) for mark in "。！？；\n. ") + 1
        end = end or limit
        yield text[:end].strip()
        text = text[end:].lstrip()
    if text:
        yield text


def parse_document(name: str, data: bytes) -> list[Passage]:
    ext = check_file(name, data)
    legacy = ext in {".xls", ".doc"}
    if legacy:
        data = _legacy(data, ext)
        ext += "x"
    if ext in {".xlsx", ".docx"}:
        _office_check(data, ext)
    parse = {".xlsx": _xlsx, ".docx": _docx, ".pdf": _pdf}.get(ext, _markdown)
    out: list[Passage] = []
    length = 0
    for passage in parse(data):
        text = passage.text.strip().replace("\x00", "")
        length += len(text)
        if length > MAX_CHARS:
            raise ParseError("正文过长，请按章节拆分。")
        check_sensitive(text)
        check_sensitive(passage.locator)
        check_sensitive(passage.scope_label)
        parts = list(_split(text))
        for i, part in enumerate(parts, 1):
            locator = ("转换副本 · " if legacy else "") + passage.locator
            if len(parts) > 1:
                locator += f" · 分段 {i}/{len(parts)}"
            out.append(
                Passage(
                    part,
                    locator,
                    passage.requires_review or (len(parts) > 1 and ext == ".xlsx"),
                    passage.scope_id,
                    passage.scope_label,
                    passage.export_blocked or legacy,
                )
            )
            if len(out) > MAX_PASSAGES:
                raise ParseError("片段数超过单次任务上限，请拆分文件。")
    if not out:
        raise ParseError("未解析出有效正文，请检查文件内容。")
    return out
