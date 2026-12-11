"""
Proposal export to PDF.

The editor's HTML is laid out on A4 pages with PyMuPDF's Story (real, searchable text, not a
screenshot). The cover picture, drawn in the browser, becomes a full-bleed first page, and the
other pages get "Page n of N" at the bottom. Pictures in the proposal (standard annexes) are sent
by the browser with the HTML, because the backend can't load them from the website.
"""
import base64
import io
import binascii
import re
from typing import Dict, Optional

import fitz  # PyMuPDF
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from api.auth import get_current_user
from api.ai_tenders import _get_owned, get_db_connection

router = APIRouter()

PAGE = fitz.paper_rect("a4")                  # 595 x 842 pt
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 62, 70, 70   # ~2.2 cm sides, ~2.5 cm top/bottom
CONTENT = PAGE + (MARGIN_X, MARGIN_TOP, -MARGIN_X, -MARGIN_BOTTOM)
MAX_IMAGES = 400
MAX_IMAGE_BYTES = 15 * 1024 * 1024

# Close to the editor's look (PROPOSAL_DOC_CSS in the frontend); Story supports a CSS subset.
PDF_CSS = """
body { font-family: sans-serif; font-size: 10.5pt; line-height: 1.4; color: #111111; }
h1 { font-size: 18pt; margin: 0 0 10pt 0; }
h2 { font-size: 13.5pt; margin: 16pt 0 6pt 0; }
h3 { font-size: 11.5pt; margin: 12pt 0 4pt 0; }
p { margin: 0 0 7pt 0; }
ul, ol { margin: 0 0 7pt 0; }
li { margin: 0 0 2pt 0; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt 0; }
th, td { border: 0.6pt solid #999999; padding: 3pt 5pt; vertical-align: top; text-align: left; }
th { font-weight: bold; }  /* cell backgrounds render as offset strips in Story */
blockquote { border-left: 2pt solid #bbbbbb; margin: 6pt 0; padding-left: 8pt; color: #444444; }
img { max-width: 100%; }
"""


class PdfRequest(BaseModel):
    html: str
    cover_jpeg: Optional[str] = None         # data URL of the cover picture
    images: Dict[str, str] = {}              # src used in the HTML -> base64 (or data URL) bytes
    file_name: str = "Proposal"


def _decode(data: str) -> bytes:
    if data.startswith("data:"):
        data = data[data.find(",") + 1:]
    try:
        return base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "A picture in the proposal could not be read")


def _clean_html(html: str) -> str:
    # TipTap wraps table cells in <p> and adds colgroup widths that Story doesn't need
    html = re.sub(r"<colgroup>.*?</colgroup>", "", html, flags=re.S)
    html = re.sub(r'\s(?:style|colwidth|colspan="1"|rowspan="1")="[^"]*"', "", html)
    html = re.sub(r"\sloading=\"[^\"]*\"", "", html)
    return html


def build_pdf(html: str, images: Dict[str, bytes], cover: Optional[bytes]) -> bytes:
    """Lay out the proposal HTML on A4 pages; returns the PDF bytes."""
    archive = fitz.Archive()
    # pictures get simple archive names; the HTML is rewritten to use them
    for i, (src, data) in enumerate(images.items()):
        name = f"img{i}" + (".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg")
        archive.add((data, name))
        html = html.replace(f'src="{src}"', f'src="{name}"')
    # pictures the browser couldn't send are dropped rather than breaking the layout
    html = re.sub(r'<img\b[^>]*\bsrc="(?!img\d+\.(?:jpg|png)")[^"]*"[^>]*>', "", html)
    html = _clean_html(html)

    story = fitz.Story(html=f"<body>{html}</body>", user_css=PDF_CSS, archive=archive)
    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    more = True
    while more:
        device = writer.begin_page(PAGE)
        more, _ = story.place(CONTENT)
        story.draw(device)
        writer.end_page()
    writer.close()

    doc = fitz.open("pdf", buf.getvalue())
    first_body_page = 0
    if cover:
        page = doc.new_page(0, width=PAGE.width, height=PAGE.height)
        try:
            page.insert_image(page.rect, stream=cover, keep_proportion=False)
        except Exception:  # noqa: BLE001 - a broken cover shouldn't stop the export
            doc.delete_page(0)
        else:
            first_body_page = 1
    total = doc.page_count - first_body_page
    for n, page in enumerate(doc.pages(first_body_page), start=1):
        text = f"Page {n} of {total}"
        width = fitz.get_text_length(text, fontname="helv", fontsize=8)
        page.insert_text(((PAGE.width - width) / 2, PAGE.height - 34), text,
                         fontname="helv", fontsize=8, color=(0.4, 0.4, 0.4))
    out = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return out


def _safe_name(name: str) -> str:
    name = re.sub(r"[^\w\- .()]+", "", name).strip() or "Proposal"
    return name[:120]


@router.post("/{ai_tender_id}/proposal/pdf")
async def proposal_pdf(ai_tender_id: int, request: PdfRequest, current_user: dict = Depends(get_current_user)):
    """The proposal as currently shown in the editor (saved or not), as a PDF file."""
    conn = get_db_connection()
    try:
        _get_owned(conn, ai_tender_id, current_user["id"])
    finally:
        conn.close()
    if not request.html.strip():
        raise HTTPException(400, "The proposal is empty – write or insert something first")
    if len(request.images) > MAX_IMAGES:
        raise HTTPException(400, "Too many pictures in the proposal")
    images = {src: _decode(b) for src, b in request.images.items()}
    if sum(len(b) for b in images.values()) > MAX_IMAGE_BYTES * 4:
        raise HTTPException(413, "The pictures in the proposal are too large to export")
    cover = _decode(request.cover_jpeg) if request.cover_jpeg else None
    try:
        pdf = build_pdf(request.html, images, cover)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"Could not build the PDF: {exc}"[:300])
    name = _safe_name(request.file_name)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'},
    )
