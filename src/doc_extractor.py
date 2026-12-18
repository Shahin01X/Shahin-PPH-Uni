"""Multi-format document text & table extractor (PDF, Excel, Word, PowerPoint, HTML, CSV)."""

from __future__ import annotations

import hashlib
import io
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from pathlib import Path
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup

logger = logging.getLogger("moodle_briefing.docs")

MAX_DOWNLOAD_BYTES = 18 * 1024 * 1024  # 18 MB safety cap (skip huge videos/zips)

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".xlsx",
    ".xlsm",
    ".xls",
    ".docx",
    ".pptx",
    ".csv",
    ".txt",
    ".md",
    ".ics",
    ".html",
    ".htm",
}

DATE_CONTEXT_RE = re.compile(
    r"(?:\b\d{1,2}\.\d{1,2}\.(?:\d{2,4})?\b|\b202[5-8]\b|\b\d{1,2}:\d{2}\b|"
    r"termin|prüfung|pruefung|klausur|test|quiz|abgabe|frist|deadline|"
    r"arbeitsauftrag|auftrag|aufgabe|aufgabenstellung|workload|hausübung|hausuebung|"
    r"übungs|uebungs|erfüll|erfuell|aussuchen|auswählen|auswaehlen|lerntagebuch|"
    r"portfolio|studienauftrag|selbststudium|virtuell|erstellen|verfassen|bearbeiten|"
    r"hochladen|upload|bis zur nächsten|bis zur naechsten|nächste einheit|"
    r"einheit|vorlesung|seminar|präsentation|praesentation|referat|"
    r"hospitation|reflexion|gespräch|gespraech|mitbringen|vorbereit|"
    r"unterlagen|benötigt|benoetigt|raum|hörsaal|hoersaal|zoom|online|"
    r"montag|dienstag|mittwoch|donnerstag|freitag|samstag|"
    r"oktober|november|dezember|jänner|jaenner|januar|februar|märz|maerz|april|mai|juni)",
    re.IGNORECASE,
)


@dataclass
class ExtractedDocument:
    source_key: str
    course_id: str
    course_name: str
    title: str
    filename: str
    doc_type: str  # course_page | page | forum | assign | pdf | excel | word | pptx | text
    url: str
    text: str
    content_hash: str


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:20]


def infer_filename_and_ext(url: str, content_disposition: str = "", content_type: str = "") -> tuple[str, str]:
    """Determine filename and lowercase extension from HTTP headers or URL."""
    filename = ""
    if content_disposition:
        m_star = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;\r\n]+)", content_disposition, re.I)
        if m_star:
            filename = unquote(m_star.group(1)).strip().strip('"')
        else:
            m = re.search(r'filename\s*=\s*"?([^";\r\n]+)"?', content_disposition, re.I)
            if m:
                filename = unquote(m.group(1)).strip()

    if not filename:
        path_part = unquote(urlparse(url).path)
        filename = Path(path_part).name

    ext = Path(filename).suffix.lower()
    ct = (content_type or "").lower().split(";")[0].strip()

    if not ext or ext not in SUPPORTED_EXTENSIONS:
        mime_map = {
            "application/pdf": ".pdf",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "application/vnd.ms-excel": ".xls",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
            "text/csv": ".csv",
            "text/plain": ".txt",
            "text/calendar": ".ics",
            "text/html": ".html",
        }
        ext = mime_map.get(ct, ext)

    return filename or "dokument", ext


def _format_cell(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        if val.hour == 0 and val.minute == 0:
            return val.strftime("%d.%m.%Y")
        return val.strftime("%d.%m.%Y %H:%M")
    if isinstance(val, date):
        return val.strftime("%d.%m.%Y")
    if isinstance(val, dt_time):
        return val.strftime("%H:%M")
    return " ".join(str(val).split()).strip()


def _extract_pdf(data: bytes, max_pages: int = 45) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            return ""
    pages_out: list[str] = []
    for idx, page in enumerate(reader.pages[:max_pages], start=1):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if txt:
            pages_out.append(f"[Seite {idx}]\n{txt}")
    return "\n\n".join(pages_out)


def _extract_xlsx(data: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    parts: list[str] = []
    try:
        for sheet_name in wb.sheetnames[:10]:
            ws = wb[sheet_name]
            rows_txt: list[str] = []
            for row_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if row_idx >= 300:
                    break
                cells = [_format_cell(c) for c in row[:20]]
                if any(cells):
                    rows_txt.append(" | ".join(cells))
            if rows_txt:
                parts.append(f"[Tabellenblatt: {sheet_name}]\n" + "\n".join(rows_txt))
    finally:
        wb.close()
    return "\n\n".join(parts)


def _extract_xls(data: bytes) -> str:
    import xlrd

    wb = xlrd.open_workbook(file_contents=data)
    parts: list[str] = []
    for sheet in wb.sheets()[:10]:
        rows_txt: list[str] = []
        for r in range(min(sheet.nrows, 300)):
            cells: list[str] = []
            for c in range(min(sheet.ncols, 20)):
                cell = sheet.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        dt = xlrd.xldate_as_datetime(cell.value, wb.datemode)
                        cells.append(_format_cell(dt))
                    except Exception:
                        cells.append(str(cell.value))
                else:
                    cells.append(_format_cell(cell.value))
            if any(cells):
                rows_txt.append(" | ".join(cells))
        if rows_txt:
            parts.append(f"[Tabellenblatt: {sheet.name}]\n" + "\n".join(rows_txt))
    return "\n\n".join(parts)


def _extract_docx(data: bytes) -> str:
    import docx

    document = docx.Document(io.BytesIO(data))
    parts: list[str] = []
    for para in document.paragraphs:
        t = " ".join(para.text.split()).strip()
        if t:
            parts.append(t)
    for t_idx, table in enumerate(document.tables[:25], start=1):
        t_rows: list[str] = []
        for row in table.rows[:200]:
            cells = [" ".join(cell.text.split()).strip() for cell in row.cells[:15]]
            if any(cells):
                t_rows.append(" | ".join(cells))
        if t_rows:
            parts.append(f"[Tabelle {t_idx}]\n" + "\n".join(t_rows))
    return "\n".join(parts)


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    slides_out: list[str] = []
    for idx, slide in enumerate(prs.slides[:80], start=1):
        lines: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                txt = " ".join(shape.text_frame.text.split()).strip()
                if txt:
                    lines.append(txt)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows[:50]:
                    cells = [" ".join(c.text.split()).strip() for c in row.cells[:12]]
                    if any(cells):
                        lines.append(" | ".join(cells))
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = " ".join(slide.notes_slide.notes_text_frame.text.split()).strip()
                if notes:
                    lines.append(f"(Notizen: {notes})")
        except Exception:
            pass
        if lines:
            slides_out.append(f"[Folie {idx}]\n" + "\n".join(lines))
    return "\n\n".join(slides_out)


def extract_text_from_bytes(data: bytes, ext: str) -> tuple[str, str]:
    """Return (extracted_text, normalized_doc_type) for supported binary/text formats."""
    ext = ext.lower()
    try:
        if ext == ".pdf":
            return _extract_pdf(data), "pdf"
        if ext in {".xlsx", ".xlsm"}:
            return _extract_xlsx(data), "excel"
        if ext == ".xls":
            return _extract_xls(data), "excel"
        if ext == ".docx":
            return _extract_docx(data), "word"
        if ext == ".pptx":
            return _extract_pptx(data), "pptx"
        if ext in {".csv", ".txt", ".md", ".ics"}:
            try:
                return data.decode("utf-8"), "text"
            except UnicodeDecodeError:
                return data.decode("latin-1", errors="replace"), "text"
        if ext in {".html", ".htm"}:
            soup = BeautifulSoup(data.decode("utf-8", errors="replace"), "html.parser")
            for bad in soup.select("script, style, nav, footer"):
                bad.decompose()
            return "\n".join(
                line.strip() for line in soup.get_text("\n").splitlines() if line.strip()
            ), "html"
    except Exception as exc:
        logger.debug("Dokument-Extraktion (%s) fehlgeschlagen: %s", ext, exc)
    return "", "unknown"


def compact_for_event_extraction(text: str, max_chars: int = 9000) -> str:
    """Keep full text for short docs; for huge PDFs, keep opening + date/schedule-relevant lines."""
    clean = text.strip()
    if len(clean) <= max_chars:
        return clean

    lines = clean.splitlines()
    head = clean[:2500]
    selected: list[str] = []
    seen_indices: set[int] = set()
    budget = max_chars - len(head) - 200

    for idx, line in enumerate(lines):
        if DATE_CONTEXT_RE.search(line):
            for neighbor in range(max(0, idx - 1), min(len(lines), idx + 3)):
                if neighbor not in seen_indices:
                    seen_indices.add(neighbor)
                    snippet = lines[neighbor].strip()
                    if snippet:
                        selected.append(snippet)
                        budget -= len(snippet) + 1
                        if budget <= 0:
                            break
        if budget <= 0:
            break

    if not selected:
        return clean[:max_chars]
    return head + "\n\n[... Relevante Termin-Auszüge ...]\n" + "\n".join(selected)
