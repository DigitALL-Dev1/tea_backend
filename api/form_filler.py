"""Fill an agency's own form files in place (Step 5 of turning documents into a proposal).

The original file is kept: only its blanks are written into, so the layout, styles, logos and
numbering stay exactly as the agency made them.

  find_slots(data, ext)          -> list of blanks, each with the text around it (label, column
                                    header, heading) so the AI knows what goes there
  apply_fills(data, ext, values) -> the same file with values written into those blanks

Supported: .docx (placeholders like [insert name], ____ lines, …… and empty table cells),
.xlsx / .xlsm (empty cells next to a label or under a column header), .pdf with fillable fields.
Old .doc / .xls and scanned or flat PDFs cannot be written in place.
"""
import io
import re
from typing import Optional

# text that marks a blank to fill: [insert name of bidder], [complete], [….], ______, ……, .......
PLACEHOLDER_RE = re.compile(r"\[[^\[\]]{1,100}\]|_{3,}|\.{5,}|…{2,}")
BLANK_CELL_RE = re.compile(r"^[\s_.…:\[\]]*$")
# a blank under/next to one of these is our offer's price: never filled, whatever the AI says
PRICE_RE = re.compile(
    r"\b(unit\s*(price|rate|cost)s?|total\s*(price|cost|amount)s?|prices?|rates?|amounts?|"
    r"sub-?totals?|grand\s*totals?|vat|tax(es)?|discounts?|lump\s*sum|offer\s*value|bid\s*value)\b",
    re.I,
)
SIGN_RE = re.compile(r"\b(signature|signed|stamp|seal)\b", re.I)
MAX_SLOTS = 400

WRITABLE = {".docx", ".xlsx", ".xlsm", ".pdf"}


class FormError(Exception):
    """The file can't be filled in place (message is shown to the user)."""


def _short(text: str, n: int = 160) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _slot(sid: str, *, kind: str, context: str, label: str = "", header: str = "",
          heading: str = "", placeholder: str = "") -> dict:
    return {
        "id": sid,
        "kind": kind,
        "heading": _short(heading, 120),
        "label": _short(label, 120),
        "column_header": _short(header, 120),
        "placeholder": _short(placeholder, 100),
        "context": _short(context, 220),
        # decided here, not by the AI: price and signature blanks always stay empty
        "price": bool(PRICE_RE.search(label + " " + header + " " + placeholder)),
        "signature": bool(SIGN_RE.search(label + " " + header + " " + placeholder)),
    }


# ---------------------------------------------------------------- Word (.docx)

def _docx_blocks(document):
    """Body paragraphs and tables in document order."""
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for el in document.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            yield Paragraph(el, document)
        elif tag == "tbl":
            yield Table(el, document)


def _run_text(p) -> str:
    return "".join(r.text for r in p.runs)


MAJOR_RE = re.compile(r"\b(schedule|annex|appendix|section|part|form)\s+([\dIVX]+|[A-Z])\b", re.I)


def _is_heading(p, text: str) -> bool:
    """Heading style, or a short paragraph that is all bold (how most agency forms do it)."""
    style = (p.style.name if p.style is not None else "") or ""
    if style.lower().startswith(("heading", "title")):
        return True
    runs = [r for r in p.runs if r.text.strip()]
    return 0 < len(text) < 100 and bool(runs) and all(r.bold for r in runs)


def _unique_cells(row):
    seen, out = set(), []
    for ci, cell in enumerate(row.cells):
        if id(cell._tc) in seen:
            continue
        seen.add(id(cell._tc))
        out.append((ci, cell))
    return out


def _docx_walk(document):
    """Yields ('p', id, paragraph, heading, previous_text) and ('cell', id, cell, heading, label, header)."""
    major, sub, last_was_major, previous = "", "", False, ""
    heading = ""
    for bi, block in enumerate(_docx_blocks(document)):
        if block.__class__.__name__ == "Paragraph":
            text = _run_text(block).strip()
            yield ("p", f"b{bi}", block, heading, previous)
            if text:
                if _is_heading(block, text):
                    if MAJOR_RE.search(text):           # "RETURNABLE PROPOSAL SCHEDULE 1"
                        major, sub, last_was_major = text, "", True
                    elif last_was_major:                # its title on the next line: "PROPOSAL FORM"
                        major, last_was_major = f"{major} – {text}", False
                    else:
                        sub = text
                    heading = major + (f" › {sub}" if sub else "")
                else:
                    last_was_major = False
                previous = text
            continue
        table = block
        rows = list(table.rows)
        header_cells = {ci: c.text.strip() for ci, c in _unique_cells(rows[0])} if rows else {}
        for ri, row in enumerate(rows):
            cells = _unique_cells(row)
            for k, (ci, cell) in enumerate(cells):
                text = cell.text.strip()
                for pi, p in enumerate(cell.paragraphs):
                    yield ("p", f"b{bi}r{ri}c{ci}p{pi}", p, heading, previous)
                if ri > 0 or len(rows) == 1:
                    label = next((c.text.strip() for _, c in reversed(cells[:k]) if c.text.strip()
                                  and not BLANK_CELL_RE.match(c.text)), "")
                    header = header_cells.get(ci, "") if ri > 0 else ""
                    if BLANK_CELL_RE.match(text) and not PLACEHOLDER_RE.search(text):
                        yield ("cell", f"b{bi}r{ri}c{ci}", cell, heading, label, header)
        first = table.rows[0].cells[0].text.strip() if rows else ""
        if first:
            previous = first


def _docx_find(data: bytes) -> list[dict]:
    import docx
    document = docx.Document(io.BytesIO(data))
    slots = []
    for item in _docx_walk(document):
        if item[0] == "p":
            _, pid, p, heading, previous = item
            text = _run_text(p)
            for k, m in enumerate(PLACEHOLDER_RE.finditer(text)):
                before = text[: m.start()]
                label = re.split(r"[.;\t]\s", before)[-1].strip()[-80:]
                slots.append(_slot(f"{pid}m{k}", kind="placeholder", context=text or previous,
                                   label=label, heading=heading, placeholder=m.group(0)))
        else:
            _, cid, _cell, heading, label, header = item
            if label or header:
                slots.append(_slot(cid, kind="table_cell", context=f"{label} | {header}".strip(" |"),
                                   label=label, header=header, heading=heading))
    return slots


def _replace_span(p, start: int, end: int, new: str) -> None:
    """Replace characters start..end of the paragraph's run text, keeping the runs' formatting."""
    pos, first = 0, True
    for run in p.runs:
        t = run.text
        rs, re_ = pos, pos + len(t)
        pos = re_
        if re_ <= start or rs >= end:
            continue
        a, b = max(start, rs) - rs, min(end, re_) - rs
        run.text = t[:a] + (new if first else "") + t[b:]
        first = False


def _docx_apply(data: bytes, values: dict[str, str]) -> bytes:
    import docx
    document = docx.Document(io.BytesIO(data))
    for item in _docx_walk(document):
        if item[0] == "p":
            _, pid, p, *_ = item
            text = _run_text(p)
            matches = list(PLACEHOLDER_RE.finditer(text))
            for k in reversed(range(len(matches))):  # right to left keeps the offsets valid
                value = values.get(f"{pid}m{k}")
                if value:
                    _replace_span(p, matches[k].start(), matches[k].end(), value)
        else:
            _, cid, cell, *_ = item
            value = values.get(cid)
            if not value:
                continue
            p = cell.paragraphs[0]
            if p.runs:
                p.runs[0].text = value
                for r in p.runs[1:]:
                    r.text = ""
            else:
                p.add_run(value)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


# ---------------------------------------------------------------- Excel (.xlsx / .xlsm)

def _xlsx_open(data: bytes, ext: str):
    import openpyxl
    return openpyxl.load_workbook(io.BytesIO(data), keep_vba=(ext == ".xlsm"))


def _xlsx_find(data: bytes, ext: str) -> list[dict]:
    from openpyxl.cell.cell import MergedCell
    wb = _xlsx_open(data, ext)
    slots = []
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        max_row, max_col = min(ws.max_row, 500), min(ws.max_column, 40)
        grid = {}
        for row in ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col):
            for c in row:
                if not isinstance(c, MergedCell) and c.value not in (None, ""):
                    grid[(c.row, c.column)] = c.value
        title = next((str(v) for (r, _), v in sorted(grid.items()) if isinstance(v, str)), "")
        for r in range(1, max_row + 1):
            row_has_text = any(isinstance(grid.get((r, c)), str) for c in range(1, max_col + 1))
            if not row_has_text:
                continue
            for c in range(1, max_col + 1):
                cell = ws.cell(r, c)
                if isinstance(cell, MergedCell) or (r, c) in grid:
                    continue
                label = next((str(grid[(r, cc)]) for cc in range(c - 1, max(0, c - 5), -1)
                              if isinstance(grid.get((r, cc)), str)), "")
                header = next((str(grid[(rr, c)]) for rr in range(r - 1, max(0, r - 60), -1)
                               if isinstance(grid.get((rr, c)), str)), "")
                if not label and not header:
                    continue
                slots.append(_slot(f"{ws.title}!{cell.coordinate}", kind="excel_cell",
                                   context=f"sheet {ws.title}, row {r}", label=label, header=header,
                                   heading=title))
    return slots


def _xlsx_apply(data: bytes, ext: str, values: dict[str, str]) -> bytes:
    wb = _xlsx_open(data, ext)
    for sid, value in values.items():
        if not value or "!" not in sid:
            continue
        sheet, coord = sid.rsplit("!", 1)
        if sheet in wb.sheetnames:
            ws = wb[sheet]
            num = value.replace(",", "").strip()
            ws[coord] = float(num) if re.fullmatch(r"-?\d+(\.\d+)?", num) else value
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------------------------------------------------------------- PDF with fillable fields

def _pdf_find(data: bytes) -> list[dict]:
    import fitz
    slots = []
    with fitz.open(stream=data, filetype="pdf") as pdf:
        if not pdf.is_form_pdf:
            raise FormError("This PDF has no fillable fields, so it can't be filled in place. Fill it by hand "
                            "or ask the buyer for the Word version.")
        for pno, page in enumerate(pdf):
            for w in page.widgets() or []:
                if w.field_type != fitz.PDF_WIDGET_TYPE_TEXT or (w.field_value or "").strip():
                    continue
                left = fitz.Rect(max(0, w.rect.x0 - 260), w.rect.y0 - 4, w.rect.x0, w.rect.y1 + 4)
                above = fitz.Rect(w.rect.x0, max(0, w.rect.y0 - 30), w.rect.x1, w.rect.y0)
                label = _short(page.get_textbox(left), 120) or _short(w.field_label or w.field_name, 120)
                header = _short(page.get_textbox(above), 120)
                slots.append(_slot(f"p{pno}:{w.xref}", kind="pdf_field", context=f"page {pno + 1}, field {w.field_name}",
                                   label=label, header=header))
    return slots


def _pdf_apply(data: bytes, values: dict[str, str]) -> bytes:
    import fitz
    with fitz.open(stream=data, filetype="pdf") as pdf:
        for pno, page in enumerate(pdf):
            for w in page.widgets() or []:
                value = values.get(f"p{pno}:{w.xref}")
                if value:
                    w.field_value = value
                    w.update()
        return pdf.tobytes(garbage=1, deflate=True)


# ---------------------------------------------------------------- public API

def find_slots(data: bytes, ext: str) -> list[dict]:
    ext = ext.lower()
    if ext == ".docx":
        slots = _docx_find(data)
    elif ext in (".xlsx", ".xlsm"):
        slots = _xlsx_find(data, ext)
    elif ext == ".pdf":
        slots = _pdf_find(data)
    elif ext in (".doc", ".xls"):
        raise FormError(f"Old {ext} files can't be written in place. Open it in Office, save it as "
                        f"{ext}x and upload that.")
    else:
        raise FormError(f"{ext or 'This'} files can't be filled in place.")
    return slots[:MAX_SLOTS]


def apply_fills(data: bytes, ext: str, values: dict[str, str]) -> bytes:
    ext = ext.lower()
    if ext == ".docx":
        return _docx_apply(data, values)
    if ext in (".xlsx", ".xlsm"):
        return _xlsx_apply(data, ext, values)
    if ext == ".pdf":
        return _pdf_apply(data, values)
    raise FormError(f"{ext} files can't be filled in place.")


def slot_prompt_line(s: dict) -> Optional[dict]:
    """What the AI sees for one blank (price/signature blanks are not sent at all)."""
    if s["price"] or s["signature"]:
        return None
    return {k: s[k] for k in ("id", "kind", "heading", "label", "column_header", "placeholder", "context") if s[k]}
