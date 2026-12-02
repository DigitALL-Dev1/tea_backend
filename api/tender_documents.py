"""Tender documents for AI processing.

Each AI tender keeps its solicitation documents (ToR, instructions to bidders, returnable forms...):
  - from UNGM: the notice page's Documents tab is scraped and every file is downloaded;
  - uploaded by the user (documents received by email, from the agency portal, etc.).
Files are stored privately under tender_docs/ (served only through the authenticated endpoint) and
their text is extracted so the AI proposal step can read them.
"""
import base64
import io
import json
import os
import re
import sqlite3
import uuid
from typing import List, Optional

import anthropic
import httpx
from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from api.auth import get_current_user
from api.ungm_notice import HEADERS, NOTICE_URL

router = APIRouter()

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "auth.db")
DOCS_DIR = os.path.join(BASE_DIR, "tender_docs")
UNGM_ROOT = "https://www.ungm.org"

ALLOWED_EXT = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".txt", ".rtf",
    ".png", ".jpg", ".jpeg", ".webp", ".zip",
}
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 300_000


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_table():
    conn = db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ai_tender_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ai_tender_id INTEGER NOT NULL,
            source TEXT NOT NULL,                 -- ungm | upload
            ungm_document_id TEXT,                -- UNGM's documentId, to skip files already fetched
            name TEXT NOT NULL,
            stored_name TEXT NOT NULL,            -- file name under tender_docs/<ai_tender_id>/
            size INTEGER NOT NULL,
            content_type TEXT,
            text TEXT,                            -- extracted text for the AI (NULL if not readable)
            uploaded_by_user_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (ai_tender_id, ungm_document_id),
            FOREIGN KEY (ai_tender_id) REFERENCES ai_tenders (id) ON DELETE CASCADE,
            CHECK (source IN ('ungm', 'upload'))
        )
    """)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_tenders)")}
    if "ungm_docs_checked_at" not in cols:
        conn.execute("ALTER TABLE ai_tenders ADD COLUMN ungm_docs_checked_at TIMESTAMP")
    for column, ddl in (
        ("documents_analysis", "TEXT"),          # JSON from the AI document analysis
        ("documents_analysis_doc_ids", "TEXT"),  # JSON list of document ids that analysis covered
        ("documents_analysed_at", "TIMESTAMP"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE ai_tenders ADD COLUMN {column} {ddl}")
    conn.commit()
    conn.close()


def _owned(conn: sqlite3.Connection, ai_tender_id: int, user: dict) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM ai_tenders WHERE id = ?", (ai_tender_id,)).fetchone()
    if not row:
        raise HTTPException(404, "AI tender not found")
    if row["moved_by_user_id"] != user["id"]:
        raise HTTPException(403, "You don't have access to this tender")
    return row


def _safe_name(name: str) -> str:
    name = os.path.basename(name or "").strip()
    name = re.sub(r"[^\w.\- ()]+", "_", name)
    return name[:150] or "document"


def _extract_text(data: bytes, ext: str) -> Optional[str]:
    """Best-effort plain text from PDF / Word / text files; None for anything else."""
    try:
        if ext == ".pdf":
            import fitz  # PyMuPDF
            with fitz.open(stream=data, filetype="pdf") as pdf:
                text = "\n".join(page.get_text() for page in pdf)
        elif ext == ".docx":
            import docx
            d = docx.Document(io.BytesIO(data))
            parts = [p.text for p in d.paragraphs]
            for table in d.tables:
                for row in table.rows:
                    parts.append(" | ".join(c.text.strip() for c in row.cells))
            text = "\n".join(parts)
        elif ext in (".txt", ".csv"):
            text = data.decode("utf-8", errors="replace")
        else:
            return None
    except Exception:
        return None
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_TEXT_CHARS] or None


def _store(conn, ai_tender_id: int, *, source: str, name: str, data: bytes,
           content_type: Optional[str], user_id: int, ungm_document_id: Optional[str] = None) -> None:
    name = _safe_name(name)
    ext = os.path.splitext(name)[1].lower()
    folder = os.path.join(DOCS_DIR, str(ai_tender_id))
    os.makedirs(folder, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(folder, stored), "wb") as f:
        f.write(data)
    conn.execute("""
        INSERT INTO ai_tender_documents (ai_tender_id, source, ungm_document_id, name, stored_name,
            size, content_type, text, uploaded_by_user_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (ai_tender_id, source, ungm_document_id, name, stored, len(data), content_type,
          _extract_text(data, ext), user_id))


def _list(conn, ai_tender_id: int) -> dict:
    rows = conn.execute("""
        SELECT d.id, d.source, d.name, d.size, d.content_type, d.created_at,
               d.text IS NOT NULL AS has_text, LENGTH(d.text) AS text_chars, u.username AS uploaded_by
        FROM ai_tender_documents d LEFT JOIN users u ON u.id = d.uploaded_by_user_id
        WHERE d.ai_tender_id = ? ORDER BY d.source = 'upload', d.id
    """, (ai_tender_id,)).fetchall()
    checked = conn.execute(
        "SELECT ungm_docs_checked_at FROM ai_tenders WHERE id = ?", (ai_tender_id,)
    ).fetchone()
    return {
        "documents": [{**dict(r), "has_text": bool(r["has_text"])} for r in rows],
        "ungm_checked_at": checked["ungm_docs_checked_at"] if checked else None,
    }


@router.get("/{ai_tender_id}/documents")
async def list_documents(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        return _list(conn, ai_tender_id)
    finally:
        conn.close()


@router.post("/{ai_tender_id}/documents/fetch-ungm")
async def fetch_ungm_documents(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """Download every file in the UNGM notice's Documents tab that isn't stored yet."""
    conn = db()
    try:
        notice_id = _owned(conn, ai_tender_id, current_user)["tender_notice_id"]
        have = {r[0] for r in conn.execute(
            "SELECT ungm_document_id FROM ai_tender_documents WHERE ai_tender_id = ? AND source = 'ungm'",
            (ai_tender_id,))}
    finally:
        conn.close()

    page_url = NOTICE_URL.format(notice_id=notice_id)
    downloaded: list[tuple[str, str, bytes, Optional[str]]] = []
    failed: list[str] = []
    try:
        # UNGM only serves documents to a session that has opened the notice page (cookie + referer).
        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True, headers=HEADERS) as client:
            page = await client.get(page_url)
            if page.status_code != 200:
                raise HTTPException(502, f"UNGM returned HTTP {page.status_code} for the notice page")
            tab = BeautifulSoup(page.text, "html.parser").find(id="documents-tab")
            links = tab.select("a.lnkShowDocument[href]") if tab else []
            for a in links:
                doc_id = (re.search(r"documentId=(\d+)", a["href"]) or [None, None])[1]
                name = re.sub(r"\s+", " ", a.get_text()).strip()
                if not doc_id or doc_id in have:
                    continue
                r = await client.get(UNGM_ROOT + a["href"], headers={"Referer": page_url, "Accept": "*/*"})
                if r.status_code != 200 or "text/html" in r.headers.get("content-type", ""):
                    failed.append(name)
                    continue
                if len(r.content) > MAX_FILE_BYTES:
                    failed.append(f"{name} (over 50 MB)")
                    continue
                cd = r.headers.get("content-disposition", "")
                m = re.search(r'filename="?([^";]+)"?', cd)
                downloaded.append((doc_id, m.group(1) if m else name, r.content,
                                   r.headers.get("content-type")))
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not reach UNGM: {exc}") from exc

    conn = db()
    try:
        for doc_id, name, data, ctype in downloaded:
            _store(conn, ai_tender_id, source="ungm", name=name, data=data, content_type=ctype,
                   user_id=current_user["id"], ungm_document_id=doc_id)
        conn.execute("UPDATE ai_tenders SET ungm_docs_checked_at = CURRENT_TIMESTAMP WHERE id = ?",
                     (ai_tender_id,))
        conn.commit()
        out = _list(conn, ai_tender_id)
    finally:
        conn.close()
    return {**out, "added": len(downloaded), "failed": failed}


@router.post("/{ai_tender_id}/documents")
async def upload_documents(
    ai_tender_id: int,
    files: List[UploadFile] = File(...),
    current_user: dict = Depends(get_current_user),
):
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        payloads = []
        for f in files:
            ext = os.path.splitext(f.filename or "")[1].lower()
            if ext not in ALLOWED_EXT:
                raise HTTPException(400, f"{f.filename}: file type {ext or '(none)'} is not allowed")
            data = await f.read()
            if len(data) > MAX_FILE_BYTES:
                raise HTTPException(413, f"{f.filename} is larger than 50 MB")
            if not data:
                raise HTTPException(400, f"{f.filename} is empty")
            payloads.append((f.filename, data, f.content_type))
        for name, data, ctype in payloads:
            _store(conn, ai_tender_id, source="upload", name=name, data=data, content_type=ctype,
                   user_id=current_user["id"])
        conn.commit()
        return _list(conn, ai_tender_id)
    finally:
        conn.close()


def _doc(conn, ai_tender_id: int, doc_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM ai_tender_documents WHERE id = ? AND ai_tender_id = ?", (doc_id, ai_tender_id)
    ).fetchone()
    if not row:
        raise HTTPException(404, "Document not found")
    return row


@router.get("/{ai_tender_id}/documents/{doc_id}/file")
async def download_document(ai_tender_id: int, doc_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        d = _doc(conn, ai_tender_id, doc_id)
    finally:
        conn.close()
    path = os.path.join(DOCS_DIR, str(ai_tender_id), d["stored_name"])
    if not os.path.isfile(path):
        raise HTTPException(404, "File is missing on the server")
    return FileResponse(path, filename=d["name"], media_type=d["content_type"] or "application/octet-stream")


@router.delete("/{ai_tender_id}/documents/{doc_id}")
async def delete_document(ai_tender_id: int, doc_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        d = _doc(conn, ai_tender_id, doc_id)
        conn.execute("DELETE FROM ai_tender_documents WHERE id = ?", (doc_id,))
        conn.commit()
        try:
            os.remove(os.path.join(DOCS_DIR, str(ai_tender_id), d["stored_name"]))
        except OSError:
            pass
        return _list(conn, ai_tender_id)
    finally:
        conn.close()


def documents_text(ai_tender_id: int) -> str:
    """All readable document text for one AI tender, for the AI proposal prompt."""
    conn = db()
    rows = conn.execute(
        "SELECT name, text FROM ai_tender_documents WHERE ai_tender_id = ? AND text IS NOT NULL ORDER BY id",
        (ai_tender_id,),
    ).fetchall()
    conn.close()
    return "\n\n".join(f'<document name="{r["name"]}">\n{r["text"]}\n</document>' for r in rows)


# ==================== AI: understand the documents (documents only) ====================

MODEL = "claude-opus-5-5"
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
MAX_PDF_PAGES = 100                      # longer PDFs are sent as extracted text
MAX_RAW_ATTACH_BYTES = 22 * 1024 * 1024  # base64 adds ~33%; keeps the request under the 32 MB limit


def _arr(item: dict) -> dict:
    return {"type": "array", "items": item}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_STR = {"type": "string"}

ANALYSIS_SCHEMA = _obj({
    "summary": _STR,
    "buyer": _STR,
    "procurement_type": _STR,
    "scope_of_work": _arr(_STR),
    "items_required": _arr(_obj({"name": _STR, "quantity": _STR, "specification": _STR})),
    "eligibility_requirements": _arr(_STR),
    "documents_to_submit": _arr(_obj({"name": _STR, "description": _STR, "source_document": _STR})),
    "evaluation_criteria": _arr(_obj({"criterion": _STR, "weight": _STR})),
    "key_dates": _arr(_obj({"event": _STR, "date": _STR})),
    "submission_instructions": _STR,
    "commercial_terms": _arr(_STR),
    "risks_and_red_flags": _arr(_STR),
    "clarification_questions": _arr(_STR),
    "documents_reviewed": _arr(_obj({"name": _STR, "what_it_is": _STR})),
})

ANSWER_SCHEMA = _obj({
    "answer": _STR,
    "found_in_documents": {"type": "boolean"},
    "quotes": _arr(_obj({"document": _STR, "quote": _STR})),
})

ANALYSE_SYSTEM = (
    "You are a bid analyst at GREEN DigitALL, a solar and renewable-energy company that bids on UN "
    "tenders. You are given the tender's solicitation documents (terms of reference, instructions to "
    "bidders, returnable forms, BoQs, drawings). Read all of them and extract what the bid team needs to "
    "prepare a compliant offer. Use only what the documents say: if something is not in them, leave the "
    "field empty ('' or []) instead of guessing, and never use outside knowledge about the tender. Keep "
    "quantities, units, dates and form names exactly as written. documents_to_submit lists every form, "
    "certificate or schedule the bidder must return, with the document that asks for it. "
    "risks_and_red_flags covers anything that could disqualify GREEN DigitALL or make the bid costly "
    "(tight deadlines, high experience or turnover thresholds, bid security, liquidated damages, site "
    "visit requirements). clarification_questions are questions worth sending to the buyer where the "
    "documents are unclear or contradict each other."
)

ASK_SYSTEM = (
    "You answer questions from a bid team about a tender, using only the tender documents provided. "
    "Do not use outside knowledge. If the documents don't answer the question, say so and set "
    "found_in_documents to false. Support the answer with short verbatim quotes and the name of the "
    "document each comes from. Be concise."
)


def _ai_content(conn, ai_tender_id: int) -> tuple[list, list[int], list[str]]:
    """Content blocks for every stored document: PDFs and images as files (Claude sees layout,
    tables and scans), other files as their extracted text. Returns (blocks, doc ids, skipped)."""
    rows = conn.execute(
        "SELECT id, name, stored_name, size, text FROM ai_tender_documents WHERE ai_tender_id = ? ORDER BY id",
        (ai_tender_id,),
    ).fetchall()
    blocks, ids, skipped = [], [], []
    budget = MAX_RAW_ATTACH_BYTES
    for r in rows:
        ext = os.path.splitext(r["name"])[1].lower()
        path = os.path.join(DOCS_DIR, str(ai_tender_id), r["stored_name"])
        block = None
        if (ext == ".pdf" or ext in IMAGE_TYPES) and r["size"] <= budget and os.path.isfile(path):
            with open(path, "rb") as f:
                data = f.read()
            pages_ok = True
            if ext == ".pdf":
                try:
                    import fitz
                    with fitz.open(stream=data, filetype="pdf") as pdf:
                        pages_ok = pdf.page_count <= MAX_PDF_PAGES
                except Exception:
                    pages_ok = False
            if pages_ok:
                b64 = base64.standard_b64encode(data).decode()
                if ext == ".pdf":
                    block = {"type": "document", "title": r["name"],
                             "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
                else:
                    blocks.append({"type": "text", "text": f"Image file: {r['name']}"})
                    block = {"type": "image",
                             "source": {"type": "base64", "media_type": IMAGE_TYPES[ext], "data": b64}}
                budget -= r["size"]
        if block is None and r["text"]:
            block = {"type": "document", "title": r["name"],
                     "source": {"type": "text", "media_type": "text/plain", "data": r["text"]}}
        if block is None:
            skipped.append(r["name"])
            continue
        blocks.append(block)
        ids.append(r["id"])
    if blocks:
        blocks[-1]["cache_control"] = {"type": "ephemeral"}  # repeat questions reuse the documents
    return blocks, ids, skipped


async def _claude_json(system: str, content: list, schema: dict, effort: str) -> dict:
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        raise HTTPException(503, "AI is not set up: add ANTHROPIC_API_KEY to tea_backend/.env and restart the backend")
    try:
        async with anthropic.AsyncAnthropic() as client, client.beta.messages.stream(
            model=MODEL,
            max_tokens=32000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=system,
            thinking={"type": "adaptive"},
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": content}],
        ) as stream:
            response = await stream.get_final_message()
    except anthropic.AuthenticationError:
        raise HTTPException(503, "ANTHROPIC_API_KEY is invalid on the server")
    except anthropic.RateLimitError:
        raise HTTPException(429, "AI rate limit reached, try again in a minute")
    except anthropic.BadRequestError as exc:
        raise HTTPException(400, f"The AI could not read these documents: {exc.message}"[:400])
    except anthropic.APIStatusError as exc:
        raise HTTPException(502, f"AI service error {exc.status_code}")
    except anthropic.APIConnectionError:
        raise HTTPException(502, "Could not reach the AI service")
    if response.stop_reason == "refusal":
        raise HTTPException(502, "The AI declined this request")
    if response.stop_reason == "max_tokens":
        raise HTTPException(502, "The AI answer was cut off, try again")
    text = next((b.text for b in response.content if b.type == "text"), "")
    return json.loads(text)


def _doc_ids(conn, ai_tender_id: int) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM ai_tender_documents WHERE ai_tender_id = ?", (ai_tender_id,))]


def _analysis_out(row: sqlite3.Row, current_ids: list[int]) -> dict:
    analysed_ids = json.loads(row["documents_analysis_doc_ids"] or "[]")
    return {
        "analysis": json.loads(row["documents_analysis"]) if row["documents_analysis"] else None,
        "analysed_at": row["documents_analysed_at"],
        "analysed_document_ids": analysed_ids,
        # documents were added or removed since the analysis ran
        "outdated": bool(row["documents_analysis"]) and sorted(analysed_ids) != sorted(current_ids),
    }


@router.get("/{ai_tender_id}/documents/analysis")
async def get_documents_analysis(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """The last saved AI analysis of this tender's documents (analysis is null if never run)."""
    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        return _analysis_out(row, _doc_ids(conn, ai_tender_id))
    finally:
        conn.close()


@router.post("/{ai_tender_id}/documents/analyse")
async def analyse_documents(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """AI reads ONLY the stored tender documents and returns a structured breakdown for the bid team."""
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        content, ids, skipped = _ai_content(conn, ai_tender_id)
    finally:
        conn.close()
    if not content:
        raise HTTPException(400, "No readable documents yet. Get them from UNGM or upload them first.")

    note = f"\n\nThese files could not be read and were not included: {', '.join(skipped)}." if skipped else ""
    analysis = await _claude_json(
        ANALYSE_SYSTEM,
        content + [{"type": "text", "text": "Analyse these tender documents." + note}],
        ANALYSIS_SCHEMA,
        effort="high",
    )

    conn = db()
    try:
        conn.execute("""
            UPDATE ai_tenders SET documents_analysis = ?, documents_analysis_doc_ids = ?,
                documents_analysed_at = CURRENT_TIMESTAMP WHERE id = ?
        """, (json.dumps(analysis, ensure_ascii=False), json.dumps(ids), ai_tender_id))
        conn.commit()
        row = _owned(conn, ai_tender_id, current_user)
        return {**_analysis_out(row, _doc_ids(conn, ai_tender_id)), "skipped": skipped}
    finally:
        conn.close()


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


@router.post("/{ai_tender_id}/documents/ask")
async def ask_documents(ai_tender_id: int, request: AskRequest, current_user: dict = Depends(get_current_user)):
    """Answer a question using ONLY the tender documents, with supporting quotes."""
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        content, _, skipped = _ai_content(conn, ai_tender_id)
    finally:
        conn.close()
    if not content:
        raise HTTPException(400, "No readable documents yet. Get them from UNGM or upload them first.")
    result = await _claude_json(
        ASK_SYSTEM,
        content + [{"type": "text", "text": f"<question>\n{request.question.strip()}\n</question>"}],
        ANSWER_SCHEMA,
        effort="medium",
    )
    return {**result, "skipped": skipped}


init_table()
