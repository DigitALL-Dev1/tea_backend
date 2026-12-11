"""Convert a tender document to HTML for the proposal editor, without AI.

- Word (.docx): paragraphs, headings, bullet/numbered lists, bold/italic/underline and tables,
  in document order.
- PDF: text blocks and detected tables per page, in reading order. Large bold text becomes headings.
- CSV: one table. TXT: paragraphs.
The output only uses tags the TipTap editor understands (h1-h3, p, strong, em, u, ul, ol, li, table).
"""
import csv
import html
import io
import re
from typing import Optional

MAX_HTML_CHARS = 2_000_000


def _esc(text: str) -> str:
    return html.escape(text or "", quote=False)


# ==================== Word ====================

def _docx_runs(paragraph) -> str:
    out = []
    for run in paragraph.runs:
        t = _esc(run.text)
        if not t:
            continue
        if run.bold:
            t = f"<strong>{t}</strong>"
        if run.italic:
            t = f"<em>{t}</em>"
        if run.underline:
            t = f"<u>{t}</u>"
        out.append(t)
    return "".join(out) or _esc(paragraph.text)


def _docx_list_kind(paragraph) -> Optional[str]:
    """'ul' / 'ol' if the paragraph is a list item (list style or Word numbering), else None."""
    style = (paragraph.style.name if paragraph.style is not None else "").lower()
    if "list" in style:
        return "ol" if "number" in style else "ul"
    ppr = paragraph._p.pPr
    if ppr is not None and ppr.numPr is not None:
        return "ul"
    return None


def _docx_table(table) -> str:
    rows = []
    for r_i, row in enumerate(table.rows):
        cells, seen = [], set()
        for cell in row.cells:
            if id(cell._tc) in seen:  # merged cells repeat the same element
                continue
            seen.add(id(cell._tc))
            tag = "th" if r_i == 0 else "td"
            text = "<br>".join(_esc(p.text) for p in cell.paragraphs if p.text.strip())
            cells.append(f"<{tag}><p>{text}</p></{tag}>")
        rows.append(f"<tr>{''.join(cells)}</tr>")
    return f"<table><tbody>{''.join(rows)}</tbody></table>" if rows else ""


def docx_to_html(data: bytes) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(io.BytesIO(data))
    parts: list[str] = []
    list_open: Optional[str] = None

    def close_list():
        nonlocal list_open
        if list_open:
            parts.append(f"</{list_open}>")
            list_open = None

    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "tbl":
            close_list()
            parts.append(_docx_table(Table(child, d)))
            continue
        if tag != "p":
            continue
        p = Paragraph(child, d)
        if not p.text.strip():
            close_list()
            continue
        style = (p.style.name if p.style is not None else "").lower()
        content = _docx_runs(p)
        m = re.match(r"heading (\d)", style)
        if m or style == "title":
            close_list()
            level = 1 if style == "title" else min(int(m.group(1)), 3)
            parts.append(f"<h{level}>{_esc(p.text)}</h{level}>")
            continue
        kind = _docx_list_kind(p)
        if kind:
            if list_open != kind:
                close_list()
                parts.append(f"<{kind}>")
                list_open = kind
            parts.append(f"<li><p>{content}</p></li>")
            continue
        close_list()
        parts.append(f"<p>{content}</p>")
    close_list()
    return "".join(parts)


# ==================== PDF ====================

def _inside(rect, box) -> bool:
    x0, y0, x1, y1 = rect
    return x0 >= box[0] - 2 and y0 >= box[1] - 2 and x1 <= box[2] + 2 and y1 <= box[3] + 2


def pdf_to_html(data: bytes) -> str:
    import fitz

    parts: list[str] = []
    with fitz.open(stream=data, filetype="pdf") as pdf:
        # the most common font size = body text; clearly larger lines become headings
        sizes: dict[float, int] = {}
        for page in pdf:
            for b in page.get_text("dict")["blocks"]:
                for line in b.get("lines", []):
                    for span in line["spans"]:
                        if span["text"].strip():
                            k = round(span["size"], 1)
                            sizes[k] = sizes.get(k, 0) + len(span["text"])
        body = max(sizes, key=sizes.get) if sizes else 11

        for page in pdf:
            items: list[tuple[float, str]] = []  # (top y, html), sorted into reading order
            boxes = []
            try:
                for t in page.find_tables().tables:
                    rows = t.extract()
                    if not rows or len(rows) < 2:
                        continue
                    boxes.append(t.bbox)
                    trs = []
                    for r_i, row in enumerate(rows):
                        tag = "th" if r_i == 0 else "td"
                        cells = "".join(
                            f"<{tag}><p>{_esc((c or '').strip()).replace(chr(10), '<br>')}</p></{tag}>" for c in row
                        )
                        trs.append(f"<tr>{cells}</tr>")
                    items.append((t.bbox[1], f"<table><tbody>{''.join(trs)}</tbody></table>"))
            except Exception:
                boxes = []

            for b in page.get_text("dict")["blocks"]:
                if b.get("type") != 0 or any(_inside(b["bbox"], box) for box in boxes):
                    continue
                lines, max_size, all_bold = [], 0.0, True
                for line in b.get("lines", []):
                    text = "".join(s["text"] for s in line["spans"]).strip()
                    if not text:
                        continue
                    lines.append(text)
                    for s in line["spans"]:
                        if s["text"].strip():
                            max_size = max(max_size, s["size"])
                            all_bold &= bool(s["flags"] & 16)
                if not lines:
                    continue
                text = " ".join(lines)
                if re.fullmatch(r"(page )?\d+( of \d+)?", text.strip(), re.IGNORECASE):
                    continue  # page numbers
                short = len(text) < 120
                if short and max_size >= body * 1.35:
                    items.append((b["bbox"][1], f"<h2>{_esc(text)}</h2>"))
                elif short and (max_size >= body * 1.12 or all_bold):
                    items.append((b["bbox"][1], f"<h3>{_esc(text)}</h3>"))
                elif all(re.match(r"^[•\-–▪●◦]\s*", ln) for ln in lines):
                    lis = "".join(
                        f"<li><p>{_esc(re.sub(r'^[•\-–▪●◦]\s*', '', ln))}</p></li>" for ln in lines
                    )
                    items.append((b["bbox"][1], f"<ul>{lis}</ul>"))
                else:
                    items.append((b["bbox"][1], f"<p>{_esc(text)}</p>"))
            parts.extend(h for _, h in sorted(items, key=lambda x: x[0]))
    return "".join(parts)


# ==================== Text / CSV ====================

def csv_to_html(data: bytes) -> str:
    text = data.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    trs = []
    for r_i, row in enumerate(rows[:2000]):
        tag = "th" if r_i == 0 else "td"
        trs.append("<tr>" + "".join(f"<{tag}><p>{_esc(c)}</p></{tag}>" for c in row) + "</tr>")
    return f"<table><tbody>{''.join(trs)}</tbody></table>" if trs else ""


def txt_to_html(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return "".join(f"<p>{_esc(p).replace(chr(10), '<br>')}</p>" for p in paras)


# ==================== Excel ====================

MAX_SHEET_ROWS = 2000


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def read_sheets(data: bytes, ext: str) -> list[tuple[str, list[list[str]]]]:
    """[(sheet name, rows of cell text)] for .xlsx/.xlsm (openpyxl) or legacy .xls (xlrd).
    Values are the saved results of formulas; empty rows and trailing empty columns are dropped."""
    sheets: list[tuple[str, list[list[str]]]] = []
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            for ws in wb.worksheets:
                rows = []
                for row in ws.iter_rows(values_only=True):
                    cells = [_cell(v) for v in row]
                    if any(cells):
                        rows.append(cells)
                    if len(rows) >= MAX_SHEET_ROWS:
                        break
                sheets.append((ws.title, rows))
        finally:
            wb.close()
    elif ext == ".xls":
        import xlrd
        book = xlrd.open_workbook(file_contents=data)
        for sh in book.sheets():
            rows = []
            for r in range(min(sh.nrows, MAX_SHEET_ROWS)):
                cells = [_cell(v) for v in sh.row_values(r)]
                if any(cells):
                    rows.append(cells)
            sheets.append((sh.name, rows))
    out = []
    for name, rows in sheets:
        width = max((max((i + 1 for i, c in enumerate(r) if c), default=0) for r in rows), default=0)
        rows = [r[:width] + [""] * (width - len(r[:width])) for r in rows]
        if rows:
            out.append((name, rows))
    return out


def sheets_text(data: bytes, ext: str) -> str:
    """Plain text of a workbook for the AI: one block per sheet, cells separated by ' | '."""
    return "\n\n".join(
        f"## Sheet: {name}\n" + "\n".join(" | ".join(r) for r in rows) for name, rows in read_sheets(data, ext)
    )


def xlsx_to_html(data: bytes, ext: str = ".xlsx") -> str:
    parts = []
    for name, rows in read_sheets(data, ext):
        trs = []
        for r_i, row in enumerate(rows):
            tag = "th" if r_i == 0 else "td"
            trs.append("<tr>" + "".join(f"<{tag}><p>{_esc(c)}</p></{tag}>" for c in row) + "</tr>")
        parts.append(f"<h3>{_esc(name)}</h3><table><tbody>{''.join(trs)}</tbody></table>")
    return "".join(parts)


CONVERTERS = {
    ".docx": docx_to_html, ".pdf": pdf_to_html, ".csv": csv_to_html, ".txt": txt_to_html,
    ".xlsx": xlsx_to_html, ".xlsm": xlsx_to_html, ".xls": lambda d: xlsx_to_html(d, ".xls"),
}


# Invisible direction/zero-width marks some PDF writers wrap every word in (U+202D word U+202C).
# Between two words they often stand in for the space, so "end mark + start mark" becomes a space.
_WORD_GAP = re.compile("\u202c\u202d")
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def _tidy(markup: str) -> str:
    markup = _INVISIBLE.sub("", _WORD_GAP.sub(" ", markup))
    markup = re.sub(r"[ \t]{2,}", " ", markup)
    # drop table rows whose cells are all empty, then tables left with no rows
    markup = re.sub(r"<tr>(?:<t[hd]><p>\s*</p></t[hd]>)+</tr>", "", markup)
    markup = re.sub(r"<table><tbody></tbody></table>", "", markup)
    return markup


def to_html(data: bytes, ext: str) -> Optional[str]:
    """HTML for the editor, or None if this file type can't be converted."""
    conv = CONVERTERS.get(ext)
    if not conv:
        return None
    return _tidy(conv(data))[:MAX_HTML_CHARS]
