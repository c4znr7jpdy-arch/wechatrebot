"""Bounded local text extraction. No external links, macros or embedded resources."""
import csv
from io import BytesIO, StringIO
import re
from zipfile import BadZipFile, ZipFile

FILE_LIMIT = 32 * 1024 * 1024
CHAR_LIMIT = 2_000_000


def inspect_file(name, data):
    if (not data or len(data) > FILE_LIMIT or len(name) > 180 or
            not re.fullmatch(r'[^\\/:*?"<>|\x00-\x1f]+\.(pdf|docx|xlsx|txt|md|csv)', name, re.I)):
        raise ValueError("文件为空、格式不支持或超过 32 MiB。")
    kind = name.rsplit(".", 1)[1].lower()
    if kind == "pdf" and not data.startswith(b"%PDF-"):
        raise ValueError("请检查 PDF 文件。")
    if kind in ("docx", "xlsx"):
        try:
            with ZipFile(BytesIO(data)) as archive:
                entries = archive.infolist()
                root = "word/document.xml" if kind == "docx" else "xl/workbook.xml"
                if (root not in archive.namelist() or len(entries) > 6000
                        or sum(e.file_size for e in entries) > 96 * 1024**2):
                    raise ValueError("文件展开后过大或格式不正确，请拆分后重试。")
        except BadZipFile as exc:
            raise ValueError("请检查 Office 文件。") from exc
    return kind


def decode(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError("请将文本另存为 UTF-8 编码。")


def collect(lines):
    total = 0
    text = []
    for index, line in enumerate(lines):
        total += len(line) + 1
        if total > CHAR_LIMIT or index > 100000:
            raise ValueError("解析后的内容超过 200 万字或 10 万行，请拆分文件。")
        if line.strip():
            text.append(line.strip())
    return "\n".join(text)


def table(rows):
    headers = next(rows, ())
    if not headers or len(headers) > 256:
        raise ValueError("请保留首行表头，列数不超过 256。")
    for row in rows:
        if len(row) > 256:
            raise ValueError("单行列数超过 256。")
        pairs = []
        for i, item in enumerate(row):
            if item is None or not str(item).strip():
                continue
            key = (headers[i] if i < len(headers) else None) or f"第{i+1}列"
            pairs.append(f"{key}：{item}")
        yield "，".join(pairs)


def csv_text(data):
    return collect(table(csv.reader(StringIO(decode(data), newline=""), strict=True)))


def extract(name, data):
    kind = inspect_file(name, data)
    if kind == "csv":
        return csv_text(data)
    if kind == "pdf":
        from pypdf import PdfReader
        pdf = PdfReader(BytesIO(data))
        if pdf.is_encrypted or len(pdf.pages) > 1000:
            raise ValueError("请先解除 PDF 加密，或拆分成不超过 1000 页的文件。")
        return collect(f"第 {i} 页\n{text}" for i, p in enumerate(pdf.pages, 1)
                       if (text := p.extract_text() or "").strip())
    if kind == "docx":
        from docx import Document
        doc = Document(BytesIO(data))
        def lines():
            yield from (p.text for p in doc.paragraphs)
            for sheet in doc.tables:
                for row in sheet.rows:
                    yield " | ".join(c.text for c in row.cells)
        return collect(lines())
    if kind == "xlsx":
        from openpyxl import load_workbook
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        def sheets():
            for sheet in book:
                if (sheet.max_row or 0) > 100001 or (sheet.max_column or 0) > 256:
                    raise ValueError("表格超出 10 万行或 256 列。")
                for row in table(iter(sheet.values)):
                    if row:
                        yield f"{sheet.title} · {row}"
        try:
            return collect(sheets())
        finally:
            book.close()
    return collect([decode(data)])


def split(text, size=512, overlap=48):
    text = text.replace("\x00", "").strip()
    if not text or len(text) > CHAR_LIMIT:
        raise ValueError("没有可读取的文字或文字超过 200 万字。扫描件需先进行文字识别。")
    chunks = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            pos = max(text.rfind(stop, start + size//2, end) for stop in ("\n", "。", "！", "？"))
            if pos > start:
                end = pos + 1
        if text[start:end].strip():
            chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = end - overlap
    return chunks
