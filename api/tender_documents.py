"""Tender documents for AI processing.

Each AI tender keeps its solicitation documents (ToR, instructions to bidders, returnable forms...):
  - from UNGM: the notice page's Documents tab is scraped and every file is downloaded;
  - uploaded by the user (documents received by email, from the agency portal, etc.).
Files are stored privately under tender_docs/ (served only through the authenticated endpoint) and
their text is extracted so the AI proposal step can read them.
"""
import asyncio
import base64
import html
import io
import json
import os
import re
import sqlite3
import uuid
import zipfile
from typing import List, Optional

import anthropic
import httpx
from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from api.auth import get_current_user
from api.ungm_notice import HEADERS, NOTICE_URL

router = APIRouter()

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "auth.db")
DOCS_DIR = os.path.join(BASE_DIR, "tender_docs")
UNGM_ROOT = "https://www.ungm.org"

ALLOWED_EXT = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx", ".csv", ".txt", ".rtf",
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
    doc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_tender_documents)")}
    for column in ("doc_type", "doc_summary"):  # set by the AI analysis (Step 1: classify each file)
        if column not in doc_cols:
            conn.execute(f"ALTER TABLE ai_tender_documents ADD COLUMN {column} TEXT")
    if "included" not in doc_cols:  # Step 3: Kowsalya ticks Include / Skip (new files start included)
        conn.execute("ALTER TABLE ai_tender_documents ADD COLUMN included INTEGER NOT NULL DEFAULT 1")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_tenders)")}
    if "ungm_docs_checked_at" not in cols:
        conn.execute("ALTER TABLE ai_tenders ADD COLUMN ungm_docs_checked_at TIMESTAMP")
    for column, ddl in (
        ("documents_analysis", "TEXT"),          # JSON from the AI document analysis
        ("documents_analysis_doc_ids", "TEXT"),  # JSON list of document ids that analysis covered
        ("documents_analysed_at", "TIMESTAMP"),
        ("documents_analysis_status", "TEXT"),   # NULL | running | done | failed
        ("documents_analysis_error", "TEXT"),
        ("documents_analysis_skipped", "TEXT"),  # JSON list of files the AI could not read
        ("documents_confirmed_ids", "TEXT"),     # Step 3: JSON list of the files confirmed for the next steps
        ("documents_confirmed_at", "TIMESTAMP"),
        ("documents_confirmed_by", "TEXT"),
        ("proposal_outline", "TEXT"),            # Step 2 (separate pipeline): JSON outline, built from the Brief
        ("proposal_outline_doc_ids", "TEXT"),    # JSON list of document ids the outline was built from
        ("outline_generated_at", "TIMESTAMP"),
        ("proposal_outline_status", "TEXT"),     # NULL | running | done | failed
        ("proposal_outline_error", "TEXT"),
        ("cited_kb_item_ids", "TEXT"),           # Step 3: JSON list, every knowledge-base item cited so far
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE ai_tenders ADD COLUMN {column} {ddl}")
    # a job running when the backend stopped will never finish
    conn.execute(
        "UPDATE ai_tenders SET documents_analysis_status = 'failed', "
        "documents_analysis_error = 'Interrupted by a backend restart, run it again' "
        "WHERE documents_analysis_status = 'running'"
    )
    conn.execute(
        "UPDATE ai_tenders SET proposal_outline_status = 'failed', "
        "proposal_outline_error = 'Interrupted by a backend restart, run it again' "
        "WHERE proposal_outline_status = 'running'"
    )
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
    """Best-effort plain text from PDF / Word / Excel / text files; None for anything else."""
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
        elif ext in (".xlsx", ".xlsm", ".xls"):
            from api.doc_to_html import sheets_text
            text = sheets_text(data, ext)
        else:
            return None
    except Exception:
        return None
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_TEXT_CHARS] or None


TEXT_EXT = (".pdf", ".docx", ".txt", ".csv", ".xlsx", ".xlsm", ".xls")


def _fill_missing_text(conn, ai_tender_id: Optional[int] = None) -> None:
    """Extract text for stored files that have none yet: files uploaded before a reader existed
    (Excel), or stored on a server that was missing PyMuPDF / python-docx at the time."""
    rows = conn.execute(
        "SELECT id, ai_tender_id, name, stored_name FROM ai_tender_documents WHERE text IS NULL"
        + (" AND ai_tender_id = ?" if ai_tender_id is not None else ""),
        (ai_tender_id,) if ai_tender_id is not None else (),
    ).fetchall()
    for r in rows:
        ext = os.path.splitext(r["name"])[1].lower()
        path = os.path.join(DOCS_DIR, str(r["ai_tender_id"]), r["stored_name"])
        if ext not in TEXT_EXT or not os.path.isfile(path):
            continue
        with open(path, "rb") as f:
            text = _extract_text(f.read(), ext)
        if text:
            conn.execute("UPDATE ai_tender_documents SET text = ? WHERE id = ?", (text, r["id"]))
    conn.commit()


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
               d.text IS NOT NULL AS has_text, LENGTH(d.text) AS text_chars, u.username AS uploaded_by,
               d.doc_type, d.doc_summary, d.included
        FROM ai_tender_documents d LEFT JOIN users u ON u.id = d.uploaded_by_user_id
        WHERE d.ai_tender_id = ? ORDER BY d.source = 'upload', d.id
    """, (ai_tender_id,)).fetchall()
    t = conn.execute(
        "SELECT ungm_docs_checked_at, documents_confirmed_ids, documents_confirmed_at, documents_confirmed_by "
        "FROM ai_tenders WHERE id = ?", (ai_tender_id,)
    ).fetchone()
    return {
        "documents": [{**dict(r), "has_text": bool(r["has_text"]), "included": bool(r["included"])} for r in rows],
        "ungm_checked_at": t["ungm_docs_checked_at"] if t else None,
        "confirmation": _confirmation(conn, ai_tender_id, t),
    }


def _included_ids(conn, ai_tender_id: int) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM ai_tender_documents WHERE ai_tender_id = ? AND included = 1 ORDER BY id", (ai_tender_id,))]


def _confirmation(conn, ai_tender_id: int, t=None) -> dict:
    """Step 3 state. The saved list only counts while it still matches the ticked files: uploading,
    deleting or re-ticking a file means the list has to be confirmed again."""
    if t is None:
        t = conn.execute(
            "SELECT documents_confirmed_ids, documents_confirmed_at, documents_confirmed_by FROM ai_tenders WHERE id = ?",
            (ai_tender_id,),
        ).fetchone()
    saved = json.loads(t["documents_confirmed_ids"] or "null") if t else None
    return {
        "confirmed": saved is not None and sorted(saved) == _included_ids(conn, ai_tender_id),
        "confirmed_at": t["documents_confirmed_at"] if t and saved is not None else None,
        "confirmed_by": t["documents_confirmed_by"] if t and saved is not None else None,
        "document_ids": saved or [],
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
    finally:
        conn.close()
    if downloaded:
        await _classify_quietly(ai_tender_id)  # Step 1, cheap: a few text samples per file
    conn = db()
    try:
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
    finally:
        conn.close()
    await _classify_quietly(ai_tender_id)  # Step 1, cheap: a few text samples per file
    conn = db()
    try:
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


class IncludeRequest(BaseModel):
    included: bool


@router.put("/{ai_tender_id}/documents/{doc_id}/include")
async def set_document_included(ai_tender_id: int, doc_id: int, request: IncludeRequest,
                                current_user: dict = Depends(get_current_user)):
    """Step 3: tick a file Include or Skip for the next steps."""
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        _doc(conn, ai_tender_id, doc_id)
        conn.execute("UPDATE ai_tender_documents SET included = ? WHERE id = ?", (int(request.included), doc_id))
        conn.commit()
        return _list(conn, ai_tender_id)
    finally:
        conn.close()


@router.post("/{ai_tender_id}/documents/confirm")
async def confirm_documents(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """Step 3: save the ticked files as the file list the next steps use, and start the Tender
    Brief pipeline on them right away (it chains into the outline pipeline once it succeeds)."""
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        ids = _included_ids(conn, ai_tender_id)
        if not ids:
            raise HTTPException(400, "Tick at least one file to include")
        conn.execute(
            "UPDATE ai_tenders SET documents_confirmed_ids = ?, documents_confirmed_at = CURRENT_TIMESTAMP, "
            "documents_confirmed_by = ? WHERE id = ?",
            (json.dumps(ids), current_user["username"], ai_tender_id),
        )
        conn.commit()
        result = _list(conn, ai_tender_id)
    finally:
        conn.close()
    _kick_brief(ai_tender_id)
    return result


@router.get("/{ai_tender_id}/documents/{doc_id}/html")
async def document_html(ai_tender_id: int, doc_id: int, current_user: dict = Depends(get_current_user)):
    """The document's content as HTML for the proposal editor, converted without AI
    (Word, PDF, CSV and TXT; headings, lists and tables are kept)."""
    from api.doc_to_html import to_html

    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        d = _doc(conn, ai_tender_id, doc_id)
    finally:
        conn.close()
    ext = os.path.splitext(d["name"])[1].lower()
    path = os.path.join(DOCS_DIR, str(ai_tender_id), d["stored_name"])
    if not os.path.isfile(path):
        raise HTTPException(404, "File is missing on the server")
    with open(path, "rb") as f:
        data = f.read()
    try:
        content = await asyncio.to_thread(to_html, data, ext)
    except Exception as exc:  # noqa: BLE001 - corrupt or unusual file
        raise HTTPException(422, f"Could not read {d['name']}: {exc}"[:300])
    if content is None:
        raise HTTPException(415, f"{ext or 'This'} files can't be added to the editor (Word, PDF, CSV and TXT can)")
    if not content.strip():
        raise HTTPException(422, f"No text found in {d['name']} (it may be a scanned PDF)")
    return {"name": d["name"], "html": content}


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

# Role of each file in the tender (Step 1 of turning documents into a proposal)
DOC_TYPES = ("instructions", "form", "specs", "price_schedule", "amendment", "contract_terms", "other")


def _norm_name(name: str) -> str:
    base = os.path.splitext(os.path.basename(name or ""))[0].lower()
    return re.sub(r"[^a-z0-9]+", "", base)


# Step 1 is done cheaply, apart from the big analysis: a small model sees each file's name and a
# few samples of its text (start of the file + evenly spread pieces), not the whole file.
CLASSIFY_MODEL = "claude-haiku-5-5"
SAMPLE_CHUNKS = 8          # pieces of text per file
SAMPLE_CHARS = 500         # characters per piece (~8 x 500 = 4,000 characters, about 1,000 tokens)
HEAD_CHUNKS = 3            # titles and headings are at the start, so take the first pieces in a row

CLASSIFY_SCHEMA = _obj({
    "documents": _arr(_obj({
        "id": {"type": "integer"},
        "category": {"type": "string", "enum": list(DOC_TYPES)},
        "what_it_is": _STR,
    })),
})

CLASSIFY_SYSTEM = (
    "You classify the files of a public tender (UN agencies, World Bank, ADB and similar) by their role. "
    "For each file you get its name and a few short samples of its text, numbered in the order they "
    "appear in the file; [1] is the start. Return one entry per file, with its id. Categories: "
    "instructions = invitation letter or instructions to bidders, submission rules, evaluation method; "
    "form = returnable forms, schedules, declarations or templates the bidder must fill in and return; "
    "specs = terms of reference, scope of work, technical specifications, drawings; "
    "price_schedule = bill of quantities, price or financial proposal forms; "
    "amendment = an amendment, addendum, corrigendum or clarification that changes the original documents; "
    "contract_terms = general or special conditions of contract, draft or sample contract; "
    "other = anything else. If a file mixes roles, pick the main one. "
    "what_it_is is one short line saying what the file contains."
)


def _sample_chunks(text: Optional[str], n: int = SAMPLE_CHUNKS, size: int = SAMPLE_CHARS) -> list[str]:
    """A few pieces of a file's text: the first HEAD_CHUNKS pieces, then pieces spread evenly
    through the rest, so a long file costs the same as a short one."""
    text = re.sub(r"\s+", " ", text or "").strip()
    chunks = [text[i:i + size] for i in range(0, len(text), size)]
    if len(chunks) <= n:
        return chunks
    rest, k = chunks[HEAD_CHUNKS:], n - HEAD_CHUNKS
    return chunks[:HEAD_CHUNKS] + [rest[int(i * len(rest) / k)] for i in range(k)]


def _esc_attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


async def classify_documents(ai_tender_id: int, only_missing: bool = True) -> int:
    """Classify the tender's files (by default only those without a type yet) in one small-model
    call; returns how many were classified. Raises HTTPException on AI errors."""
    conn = db()
    try:
        rows = conn.execute(
            "SELECT id, name, text FROM ai_tender_documents WHERE ai_tender_id = ?"
            + (" AND doc_type IS NULL" if only_missing else "") + " ORDER BY id",
            (ai_tender_id,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return 0
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        raise HTTPException(503, "AI is not set up: add ANTHROPIC_API_KEY to tea_backend/.env and restart the backend")
    files = []
    for r in rows:
        chunks = _sample_chunks(r["text"])
        body = "\n".join(f"[{i + 1}] {c}" for i, c in enumerate(chunks)) or \
            "(no text could be read from this file, e.g. a scan or picture: judge by its name)"
        files.append(f'<file id="{r["id"]}" name="{_esc_attr(r["name"])}" '
                     f'text_length="{len(r["text"] or "")}">\n{body}\n</file>')
    try:
        async with anthropic.AsyncAnthropic() as client:
            response = await client.messages.create(
                model=CLASSIFY_MODEL,
                max_tokens=4000,
                system=CLASSIFY_SYSTEM,
                output_config={"format": {"type": "json_schema", "schema": CLASSIFY_SCHEMA}},
                messages=[{"role": "user", "content": "\n\n".join(files)}],
            )
    except anthropic.APIStatusError as exc:
        raise HTTPException(502, f"AI service error {exc.status_code} while classifying the files")
    except anthropic.APIConnectionError:
        raise HTTPException(502, "Could not reach the AI service")
    if response.stop_reason in ("refusal", "max_tokens"):
        raise HTTPException(502, "The AI could not classify the files, try again")
    text = next((b.text for b in response.content if b.type == "text"), "")
    wanted = {r["id"] for r in rows}
    done = 0
    conn = db()
    try:
        for item in json.loads(text).get("documents", []):
            if item.get("id") in wanted and item.get("category") in DOC_TYPES:
                conn.execute(
                    "UPDATE ai_tender_documents SET doc_type = ?, doc_summary = ? WHERE id = ?",
                    (item["category"], (item.get("what_it_is") or "")[:300], item["id"]),
                )
                done += 1
        conn.commit()
    finally:
        conn.close()
    return done


async def _classify_quietly(ai_tender_id: int) -> None:
    """Classify new files after an upload or UNGM fetch. A failure only leaves them without a
    type: the next upload or the analysis tries again."""
    try:
        await asyncio.wait_for(classify_documents(ai_tender_id), timeout=45)
    except Exception as exc:  # noqa: BLE001
        print(f"Classifying documents of AI tender {ai_tender_id} failed: {exc}")


def _documents_reviewed(conn, ai_tender_id: int) -> list[dict]:
    """Step 1 result in the shape the analysis has always returned."""
    return [
        {"name": r["name"], "category": r["doc_type"], "what_it_is": r["doc_summary"] or ""}
        for r in conn.execute(
            "SELECT name, doc_type, doc_summary FROM ai_tender_documents "
            "WHERE ai_tender_id = ? AND doc_type IS NOT NULL ORDER BY id", (ai_tender_id,))
    ]


# Step 2: the rules of the tender. Every rule carries where it was found, so the team can check it.
_RULE = _obj({"value": _STR, "source": _STR})            # value '' = not stated in the documents
_RULE_LIST = _arr(_obj({"rule": _STR, "source": _STR}))

TENDER_RULES_SCHEMA = _obj({
    "submission_deadline": _RULE,       # date, time and time zone exactly as written
    "submission_method": _RULE,         # e-tendering portal / email / sealed hard copy
    "submission_address": _RULE,        # portal URL, email address or physical address
    "language": _RULE,
    "currency": _RULE,
    "bid_validity": _RULE,
    "clarification_deadline": _RULE,
    "envelopes": _obj({
        "structure": {"type": "string", "enum": ["separate_technical_financial", "single", "not_stated"]},
        "details": _STR,
        "source": _STR,
    }),
    "format_requirements": _RULE_LIST,  # file types, signed/stamped, max size, copies, fonts...
    "page_limits": _RULE_LIST,
    "file_naming": _RULE_LIST,
    "evaluation": _obj({
        "method": {"type": "string", "enum": [
            "lowest_price_compliant", "quality_cost_weighted", "pass_fail_only", "other", "not_stated",
        ]},
        "technical_weight": _STR,
        "financial_weight": _STR,
        "minimum_technical_score": _STR,
        "details": _STR,
        "source": _STR,
    }),
})

ANALYSIS_SCHEMA = _obj({
    "summary": _STR,
    "buyer": _STR,
    "procurement_type": _STR,
    "lots": _arr(_obj({"number": _STR, "title": _STR, "description": _STR})),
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
    "If an amendment changes a date, quantity or "
    "requirement, use the amended value everywhere and mention the change. "
    "risks_and_red_flags covers anything that could disqualify GREEN DigitALL or make the bid costly "
    "(tight deadlines, high experience or turnover thresholds, bid security, liquidated damages, site "
    "visit requirements). clarification_questions are questions worth sending to the buyer where the "
    "documents are unclear or contradict each other. lots lists each lot, package or slice the tender is "
    "split into, with its number, title and a short description, when the documents say bidders may bid "
    "on one or more separate lots; leave it empty ([]) when the tender is a single lot/package."
)

RULES_SYSTEM = (
    "You are a bid analyst at GREEN DigitALL reading a UN tender's solicitation documents. Use only "
    "what the documents say. If an amendment changes a rule, use the amended rule and cite the "
    "amendment. "
    "Extract the rules of the tender: submission deadline (date, time and time zone "
    "exactly as written), submission method (e-tendering portal, email or sealed hard copy) and the "
    "address/portal/email, language, currency, bid validity period, clarification deadline; envelopes: "
    "separate_technical_financial if the technical and financial offers must be submitted separately "
    "(separate envelopes, files, emails or portal sections), single if one combined offer, otherwise "
    "not_stated; format requirements (file types, signed and stamped, maximum file size, number of "
    "copies), page limits and required file names, each as its own entry; evaluation: "
    "lowest_price_compliant (lowest priced offer that meets the requirements), quality_cost_weighted "
    "(technical and financial scores combined with weights; give each weight and the minimum technical "
    "score as written), pass_fail_only (e.g. pre-qualification with no price), or other. For every rule "
    "set source to the document name and section/clause/page it comes from; when the documents don't "
    "state a rule, leave value and source as '' - never assume a usual UN practice. "
)

# Step 3: one row per requirement (compliance matrix)
REQUIREMENT_CATEGORIES = ("eligibility", "technical", "documentation", "commercial", "financial", "legal", "submission", "other")
PROPOSAL_PARTS = (
    "cover_letter", "company_profile", "eligibility_documents", "understanding_and_approach",
    "technical_solution", "work_plan", "team_and_cvs", "past_experience", "quality_and_risk",
    "forms_and_declarations", "price_schedule", "commercial_terms", "other",
)
COMPLIANCE_SCHEMA = _obj({
    "requirements": _arr(_obj({
        "requirement": _STR,
        "quote": _STR,
        "document": _STR,
        "page": _STR,
        "category": {"type": "string", "enum": list(REQUIREMENT_CATEGORIES)},
        "obligation": {"type": "string", "enum": ["mandatory", "optional"]},
        "proposal_part": {"type": "string", "enum": list(PROPOSAL_PARTS)},
        "answered_by": _STR,
    })),
})

COMPLIANCE_SYSTEM = (
    "You are a bid analyst at GREEN DigitALL building the compliance matrix for a UN tender from its "
    "solicitation documents. Use only what the documents say. "
    "List every requirement the bidder must meet or respond to, one row per requirement: eligibility "
    "and qualification criteria, technical specifications and deliverables, documents and forms to "
    "submit, commercial terms (delivery, warranty, payment, validity), financial/price requirements, "
    "legal conditions, and submission instructions. Split a clause that contains several separate "
    "obligations into several rows; don't repeat the same requirement twice. If an amendment changes a "
    "requirement, use the amended version and cite the amendment. "
    "For each row: requirement is a short plain-English statement of what we must do or provide; "
    "quote is the exact sentence(s) copied word for word from the document (no paraphrasing, keep it "
    "under 60 words, use ... for cuts); document is the file name; page is the page number as 'p. 12' "
    "when the document has pages, otherwise the section or clause number (e.g. 'Section 3.2', "
    "'Sheet BoQ, row 14'); obligation is mandatory when the text uses shall/must/required/will be "
    "rejected/minimum or the requirement is a pass/fail criterion, optional when it says "
    "should/may/desirable/preferred/advantage or only earns extra points; proposal_part is the part of "
    "our proposal that answers it; answered_by names the exact form, annex, schedule or proposal "
    "section that answers it (e.g. 'Form C - Technical Proposal Form', 'CV of Project Manager', "
    "'Price Schedule (BoQ.xlsx)'). Order the rows as they appear in the documents."
)

# Step 1 (Tender Brief): the forms the bidder must fill in, sign or return
FORMS_SCHEMA = _obj({
    "forms": _arr(_obj({
        "name": _STR,
        "document": _STR,
        "page": _STR,
        "purpose": _STR,
        "envelope": {"type": "string", "enum": ["technical", "financial", "single", "not_stated"]},
        "mandatory": {"type": "boolean"},
        "signature_required": {"type": "boolean"},
        "notes": _STR,
    })),
})

FORMS_SYSTEM = (
    "You are a bid manager at GREEN DigitALL reading a UN tender's solicitation documents. Use only "
    "what the documents say. List every form, schedule, annex or template in the documents that the "
    "bidder must fill in, sign or return (e.g. proposal submission form, bidder details, declarations, "
    "technical proposal form, price schedule / BoQ, CV template, performance statement). Give its name "
    "exactly as in the documents, the file it is in, the page or section, its purpose, which envelope "
    "it goes in, whether it is mandatory, whether it needs a signature/stamp, and notes (e.g. 'one per "
    "key expert', 'do not change the format', 'only if a joint venture'). Do not list forms that are "
    "for the buyer's internal use."
)

# Step 2 (separate pipeline, runs after the Tender Brief): proposal outline, with what each section
# needs from the GREEN knowledge base (see api/knowledge_base.py)
NEED_TYPES = ("CV", "CERTIFICATE", "PROJECT_REFERENCE", "FINANCIAL_STATEMENT", "DATASHEET", "ORG_CHART", "OTHER")

OUTLINE_SCHEMA = _obj({
    "sections": _arr(_obj({
        "section": _STR,
        "reason": _STR,
        "tor_refs": _arr(_STR),
        "needs": _arr(_obj({
            "type": {"type": "string", "enum": list(NEED_TYPES)},
            "role": _STR,
            "code": _STR,
        })),
    })),
})

OUTLINE_SYSTEM = (
    "You are a bid manager at GREEN DigitALL planning the proposal for a UN tender. Use only what the "
    "solicitation documents say. You are also given the Tender Brief already extracted from these same "
    "documents (lots, rules and evaluation/scoring, the compliance matrix, the list of forms to fill "
    "in): use it to align the outline with the scoring table and the forms, but build the outline "
    "itself from the documents.\n"
    "Build the outline of our proposal, one entry per section, in the buyer's order. If the documents "
    "(ToR, instructions to bidders, technical proposal form, evaluation criteria) prescribe a structure, "
    "'section' is EXACTLY the buyer's own number and heading, word for word (e.g. '4. Key personnel') - "
    "do not rename, merge or reorder them. If nothing is prescribed, build sections that follow the "
    "order of the evaluation criteria.\n"
    "For each section: 'reason' says in a few words why it matters, citing the scoring table or ToR "
    "(e.g. 'Section III, 25 pts', 'Mandatory, Section I'); 'tor_refs' lists the ToR/evaluation clauses "
    "it answers (e.g. 'Section II §6'); 'needs' lists every item our knowledge base should supply to "
    "write this section: a CV for each named key expert role, a certificate, a project reference, a "
    "financial statement, a datasheet, an org chart, or something else (type OTHER). For a CV, role is "
    "the expert's role exactly as the ToR names it (e.g. 'Team Leader'); for a CERTIFICATE, DATASHEET "
    "or OTHER, code is the item's plain-language name, the way a bid library would title it (e.g. "
    "'Certificate of Registration', 'business licence', 'solar module datasheet') - not an internal "
    "code. Leave the field that doesn't apply ('' for role or code) empty. A purely narrative section "
    "that needs nothing from the library has an empty needs list."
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
    _fill_missing_text(conn, ai_tender_id)
    rows = conn.execute(
        "SELECT id, name, stored_name, size, text FROM ai_tender_documents "
        "WHERE ai_tender_id = ? AND included = 1 ORDER BY id",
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


async def _claude_json(system: str, content: list, schema: dict, effort: str, max_tokens: int = 64000,
                       step: str = "") -> dict:
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        raise HTTPException(503, "AI is not set up: add ANTHROPIC_API_KEY to tea_backend/.env and restart the backend")
    try:
        async with anthropic.AsyncAnthropic() as client, client.beta.messages.stream(
            model=MODEL,
            max_tokens=max_tokens,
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
        raise HTTPException(502, f"The AI answer{' for the ' + step if step else ''} was too long and was cut off. Try again; if it keeps failing, remove documents that aren't needed")
    text = next((b.text for b in response.content if b.type == "text"), "")
    return json.loads(text)


def _doc_ids(conn, ai_tender_id: int) -> list[int]:
    """The files the analysis works on: those included in Step 3."""
    return _included_ids(conn, ai_tender_id)


def _analysis_out(row: sqlite3.Row, current_ids: list[int]) -> dict:
    analysed_ids = json.loads(row["documents_analysis_doc_ids"] or "[]")
    return {
        "analysis": json.loads(row["documents_analysis"]) if row["documents_analysis"] else None,
        "analysed_at": row["documents_analysed_at"],
        "analysed_document_ids": analysed_ids,
        # documents were added or removed since the analysis ran
        "outdated": bool(row["documents_analysis"]) and sorted(analysed_ids) != sorted(current_ids),
        "status": row["documents_analysis_status"],   # null | running | done | failed
        "error": row["documents_analysis_error"],
        "skipped": json.loads(row["documents_analysis_skipped"] or "[]"),
    }


@router.get("/{ai_tender_id}/documents/analysis")
async def get_documents_analysis(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """The last saved AI analysis of this tender's documents (analysis is null if never run),
    plus the status of a running analysis. Poll this while status is 'running'."""
    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        return _analysis_out(row, _doc_ids(conn, ai_tender_id))
    finally:
        conn.close()


_running_jobs: set[asyncio.Task] = set()  # keep references so tasks aren't garbage-collected


def _kick_brief(ai_tender_id: int) -> None:
    """Starts the Tender Brief pipeline (Step 1) in the background unless it's already running.
    Called right after Confirm files, and from the manual re-analyse endpoint."""
    conn = db()
    try:
        started = conn.execute(
            "UPDATE ai_tenders SET documents_analysis_status = 'running', documents_analysis_error = NULL "
            "WHERE id = ? AND COALESCE(documents_analysis_status, '') <> 'running'",
            (ai_tender_id,),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if started:
        task = asyncio.create_task(_brief_job(ai_tender_id))
        _running_jobs.add(task)
        task.add_done_callback(_running_jobs.discard)


def _kick_outline(ai_tender_id: int) -> None:
    """Starts the proposal outline pipeline (Step 2) in the background unless it's already
    running. Called automatically once the Tender Brief finishes, and from the manual endpoint."""
    conn = db()
    try:
        started = conn.execute(
            "UPDATE ai_tenders SET proposal_outline_status = 'running', proposal_outline_error = NULL "
            "WHERE id = ? AND COALESCE(proposal_outline_status, '') <> 'running'",
            (ai_tender_id,),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if started:
        task = asyncio.create_task(_outline_job(ai_tender_id))
        _running_jobs.add(task)
        task.add_done_callback(_running_jobs.discard)


@router.post("/{ai_tender_id}/documents/analyse", status_code=202)
async def analyse_documents(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """(Re-)starts the Tender Brief pipeline on ONLY the stored tender documents in the background
    (it takes 1-2 minutes, longer than a proxy like nginx waits) and returns at once with status
    'running'. Poll GET /{ai_tender_id}/documents/analysis until status is 'done' or 'failed'.
    On success this also starts the outline pipeline (GET/POST .../documents/outline)."""
    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        if not conn.execute("SELECT 1 FROM ai_tender_documents WHERE ai_tender_id = ?", (ai_tender_id,)).fetchone():
            raise HTTPException(400, "No documents yet. Get them from UNGM or upload them first.")
        if not _confirmation(conn, ai_tender_id)["confirmed"]:
            raise HTTPException(400, "Confirm the file list first (tick Include / Skip, then Confirm files)")
    finally:
        conn.close()
    _kick_brief(ai_tender_id)
    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        return _analysis_out(row, _doc_ids(conn, ai_tender_id))
    finally:
        conn.close()


async def _brief_job(ai_tender_id: int) -> None:
    """Background job for Step 1, the Tender Brief: classification, overview (incl. lots), rules
    (deadlines, evaluation/scoring...), compliance matrix and the forms list. Stores the result or
    a readable error; never raises. On success it starts the outline pipeline (Step 2)."""
    try:
        conn = db()
        try:
            content, ids, skipped = _ai_content(conn, ai_tender_id)
        finally:
            conn.close()
        await classify_documents(ai_tender_id)  # only files without a type yet (small model)
        if not content:
            raise HTTPException(400, "None of the documents can be read by the AI (only PDF, Word, Excel, text and images can)")
        note = f"\n\nThese files could not be read and were not included: {', '.join(skipped)}." if skipped else ""
        # Overview (incl. lots), rules, compliance matrix and forms are separate calls: one schema
        # for everything is too large for structured output.
        analysis, rules, compliance, forms = await asyncio.gather(
            _claude_json(
                ANALYSE_SYSTEM,
                content + [{"type": "text", "text": "Analyse these tender documents." + note}],
                ANALYSIS_SCHEMA,
                effort="high",
                step="document overview",
            ),
            _claude_json(
                RULES_SYSTEM,
                content + [{"type": "text", "text": "Extract the rules of this tender." + note}],
                TENDER_RULES_SCHEMA,
                effort="medium",
                step="tender rules",
            ),
            _claude_json(
                COMPLIANCE_SYSTEM,
                content + [{"type": "text", "text": "Build the compliance matrix for this tender." + note}],
                COMPLIANCE_SCHEMA,
                effort="medium",
                step="requirement list",
            ),
            _claude_json(
                FORMS_SYSTEM,
                content + [{"type": "text", "text": "List the forms to fill in for this tender." + note}],
                FORMS_SCHEMA,
                effort="medium",
                step="forms list",
            ),
        )
        analysis["tender_rules"] = rules
        analysis["requirements"] = compliance["requirements"]
        analysis["forms"] = forms["forms"]
        conn = db()
        analysis["documents_reviewed"] = _documents_reviewed(conn, ai_tender_id)
        conn.execute("""
            UPDATE ai_tenders SET documents_analysis = ?, documents_analysis_doc_ids = ?,
                documents_analysis_skipped = ?, documents_analysed_at = CURRENT_TIMESTAMP,
                documents_analysis_status = 'done', documents_analysis_error = NULL
            WHERE id = ?
        """, (json.dumps(analysis, ensure_ascii=False), json.dumps(ids), json.dumps(skipped), ai_tender_id))
        conn.commit()
        conn.close()
    except Exception as exc:  # noqa: BLE001 - store it so the UI can show it
        error = str(exc.detail) if isinstance(exc, HTTPException) else f"Tender Brief failed: {exc}"
        conn = db()
        conn.execute(
            "UPDATE ai_tenders SET documents_analysis_status = 'failed', documents_analysis_error = ? WHERE id = ?",
            (error[:400], ai_tender_id),
        )
        conn.commit()
        conn.close()
        return
    _kick_outline(ai_tender_id)  # Step 2 starts automatically once the Brief is ready


def _outline_out(conn: sqlite3.Connection, row: sqlite3.Row, current_ids: list[int]) -> dict:
    outline_ids = json.loads(row["proposal_outline_doc_ids"] or "[]")
    outline = json.loads(row["proposal_outline"]) if row["proposal_outline"] else None
    if outline:
        from api.knowledge_base import match_needs  # here: that module imports this one
        for section in outline.get("sections", []):
            section["needs"] = match_needs(conn, section.get("needs", []))
    return {
        "outline": outline,
        "generated_at": row["outline_generated_at"],
        "outline_document_ids": outline_ids,
        # documents were added or removed since the outline was built
        "outdated": bool(row["proposal_outline"]) and sorted(outline_ids) != sorted(current_ids),
        "status": row["proposal_outline_status"],   # null | running | done | failed
        "error": row["proposal_outline_error"],
    }


@router.get("/{ai_tender_id}/documents/outline")
async def get_proposal_outline(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """The last saved Step 2 outline (outline is null if never run), plus the status of a running
    job. Poll this while status is 'running'."""
    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        return _outline_out(conn, row, _doc_ids(conn, ai_tender_id))
    finally:
        conn.close()


@router.post("/{ai_tender_id}/documents/outline", status_code=202)
async def start_proposal_outline(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """(Re-)starts Step 2, the proposal outline, from the last saved Tender Brief, without
    re-running the Brief itself."""
    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        if not row["documents_analysis"]:
            raise HTTPException(400, "Run 'Analyse documents' first: the outline is built from the Tender Brief.")
    finally:
        conn.close()
    _kick_outline(ai_tender_id)
    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        return _outline_out(conn, row, _doc_ids(conn, ai_tender_id))
    finally:
        conn.close()


# ---------------------------------------------------------------- Step 3: draft one section

SECTION_DRAFT_SCHEMA = _obj({
    "html": _STR,
    "citations": _arr(_obj({"item_id": {"type": "integer"}, "title": _STR})),
})

SECTION_DRAFT_SYSTEM = (
    "You are a bid writer at GREEN DigitALL drafting one section of a UN tender proposal. You are given "
    "the tender's own solicitation documents (for the ToR wording and scoring that apply to this "
    "section) and the GREEN knowledge base material (CVs, certificates, project references, financial "
    "statements, datasheets...) that this section needs.\n"
    "Write ONLY this section's body - no heading, that is added separately - as clean HTML (paragraphs, "
    "and a <ul>/<ol> list where that reads better). Answer exactly what the ToR asks of this section and "
    "why it scores well, using ONLY facts actually present in the tender documents or the knowledge base "
    "material given to you: never invent a name, number, date or qualification.\n"
    "End every sentence that states a fact drawn from a knowledge base item (a person's experience, a "
    "certificate's validity, a project's value, a financial figure...) with a citation in this exact "
    "form: '\U0001F4CE <the item's title>' (e.g. '\U0001F4CE CV – J. Kila'). If a need has no matching "
    "knowledge base item, still write the section from the tender documents alone and close with a short "
    "note of what is still missing (e.g. 'Team Leader CV to be added').\n"
    "A knowledge base item marked '(scanned image on file, not machine-readable)' already exists and is "
    "already a signed/stamped original - its picture is attached right after this section automatically, "
    "so cite it like any other item, but never say it still needs to be uploaded or supplied; only note, "
    "if true, that a specific detail (a name, a date) could not be read off it and should be checked.\n"
    "citations lists, once each, every knowledge base item you actually cited (its id and title, copied "
    "exactly from the material given to you)."
)


class SectionNeed(BaseModel):
    type: str
    role: str = ""
    code: str = ""


class DraftSectionRequest(BaseModel):
    section: str = Field(min_length=1, max_length=300)
    reason: str = ""
    tor_refs: list[str] = []
    needs: list[SectionNeed] = []


@router.post("/{ai_tender_id}/documents/outline/sections/draft")
async def draft_outline_section(ai_tender_id: int, request: DraftSectionRequest,
                                 current_user: dict = Depends(get_current_user)):
    """Step 3: drafts one proposal section from the tender documents plus whatever the GREEN
    knowledge base has for its needs, citing the knowledge-base item behind every fact."""
    from api.knowledge_base import matched_items_for_needs

    conn = db()
    try:
        _owned(conn, ai_tender_id, current_user)
        content, _, skipped = _ai_content(conn, ai_tender_id)
        kb_items = matched_items_for_needs(conn, [n.model_dump() for n in request.needs])
    finally:
        conn.close()
    if not content:
        raise HTTPException(400, "No readable documents yet. Get them from UNGM or upload them first.")

    def _kb_body(it: sqlite3.Row) -> str:
        if it["text"] or it["summary"]:
            return (it["text"] or it["summary"]).strip()[:20_000]
        name = it["original_name"] or it["stored_name"] or ""
        if it["stored_name"] and os.path.splitext(name)[1].lower() in IMAGE_TYPES:
            return "(scanned image on file, not machine-readable)"
        return "(no stored content for this item)"

    kb_text = "\n\n".join(
        f"[KB#{it['id']}] {it['title'] or it['role'] or it['code']} "
        f"({it['type']}{', ' + it['company'] if it['company'] else ''})\n{_kb_body(it)}"
        for it in kb_items
    ) or "(nothing in the GREEN knowledge base covers this section's needs yet)"

    note = f"\n\nThese tender files could not be read and were not included: {', '.join(skipped)}." if skipped else ""
    result = await _claude_json(
        SECTION_DRAFT_SYSTEM,
        content + [
            {"type": "text", "text": "Section to write:\n" + json.dumps({
                "section": request.section, "reason": request.reason, "tor_refs": request.tor_refs,
            }, ensure_ascii=False)},
            {"type": "text", "text": "GREEN knowledge base material for this section:\n" + kb_text},
            {"type": "text", "text": "Write this section." + note},
        ],
        SECTION_DRAFT_SCHEMA,
        effort="medium",
        step=f'drafting "{request.section}"',
    )

    cited_ids = sorted({c["item_id"] for c in result.get("citations", [])})
    if cited_ids:
        conn = db()
        try:
            row = conn.execute("SELECT cited_kb_item_ids FROM ai_tenders WHERE id = ?", (ai_tender_id,)).fetchone()
            existing = set(json.loads(row["cited_kb_item_ids"] or "[]")) if row else set()
            conn.execute(
                "UPDATE ai_tenders SET cited_kb_item_ids = ? WHERE id = ?",
                (json.dumps(sorted(existing | set(cited_ids))), ai_tender_id),
            )
            conn.commit()
        finally:
            conn.close()

    # a stamp, signature or photo can't be "read" as text - show the actual picture, not just its citation
    from api.knowledge_base import KB_FILES_DIR

    images = []
    for it in kb_items:
        if it["id"] not in cited_ids or not it["stored_name"]:
            continue
        name = it["original_name"] or it["stored_name"]
        ext = os.path.splitext(name)[1].lower()
        if ext not in IMAGE_TYPES:
            continue
        path = os.path.join(KB_FILES_DIR, it["stored_name"])
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as f:
            b64 = base64.standard_b64encode(f.read()).decode()
        title = it["title"] or name
        images.append(
            f'<figure><img src="data:{IMAGE_TYPES[ext]};base64,{b64}" alt="{html.escape(title)}">'
            f'<figcaption>\U0001F4CE {html.escape(title)}</figcaption></figure>'
        )
    if images:
        result["html"] += "".join(images)
    return result


@router.get("/{ai_tender_id}/documents/outline/sections/citations")
async def get_cited_knowledge_base_items(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """Every knowledge base item Step 3 has cited so far for this tender - the CVs, certificates
    etc. to attach to the submitted proposal package."""
    from api.knowledge_base import _item_out

    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        ids = json.loads(row["cited_kb_item_ids"] or "[]")
        if not ids:
            return {"items": []}
        placeholders = ",".join("?" * len(ids))
        items = conn.execute(f"SELECT * FROM kb_items WHERE id IN ({placeholders})", ids).fetchall()
        return {"items": [_item_out(r) for r in items]}
    finally:
        conn.close()


@router.get("/{ai_tender_id}/documents/outline/sections/citations/zip")
async def download_cited_knowledge_base_items(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """A zip of the actual files behind every cited knowledge base item that has one (a library
    entry with no separate file - use 'Add standard annexes' for those instead)."""
    from api.knowledge_base import KB_FILES_DIR

    conn = db()
    try:
        row = _owned(conn, ai_tender_id, current_user)
        ids = json.loads(row["cited_kb_item_ids"] or "[]")
        items = []
        if ids:
            placeholders = ",".join("?" * len(ids))
            items = conn.execute(
                f"SELECT * FROM kb_items WHERE id IN ({placeholders}) AND stored_name IS NOT NULL", ids
            ).fetchall()
    finally:
        conn.close()
    if not items:
        raise HTTPException(404, "No attachable files among the cited knowledge base items yet")
    buf = io.BytesIO()
    used_names: set = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for it in items:
            path = os.path.join(KB_FILES_DIR, it["stored_name"])
            if not os.path.isfile(path):
                continue
            name = it["original_name"] or it["stored_name"]
            if name in used_names:
                name = f"{it['id']}_{name}"
            used_names.add(name)
            zf.write(path, arcname=name)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="tender_{ai_tender_id}_annexes.zip"',
    })


async def _outline_job(ai_tender_id: int) -> None:
    """Background job for Step 2, the proposal outline: reads the raw tender documents again (for
    the buyer's exact headings/numbering) together with the Step 1 Tender Brief as context (lots,
    rules, forms, compliance matrix). Stores the result or a readable error; never raises."""
    try:
        conn = db()
        try:
            row = conn.execute("SELECT * FROM ai_tenders WHERE id = ?", (ai_tender_id,)).fetchone()
            content, ids, skipped = _ai_content(conn, ai_tender_id)
        finally:
            conn.close()
        if not content:
            raise HTTPException(400, "None of the documents can be read by the AI (only PDF, Word, Excel, text and images can)")
        brief = json.loads(row["documents_analysis"] or "{}")
        brief_context = {k: brief.get(k) for k in (
            "lots", "evaluation_criteria", "key_dates", "tender_rules", "forms", "requirements",
        )}
        note = f"\n\nThese files could not be read and were not included: {', '.join(skipped)}." if skipped else ""
        outline = await _claude_json(
            OUTLINE_SYSTEM,
            content + [
                {"type": "text", "text": "Tender Brief already extracted from these documents (for context):\n"
                 + json.dumps(brief_context, ensure_ascii=False)},
                {"type": "text", "text": "Build the proposal outline." + note},
            ],
            OUTLINE_SCHEMA,
            effort="medium",
            step="proposal outline",
        )
        conn = db()
        conn.execute("""
            UPDATE ai_tenders SET proposal_outline = ?, proposal_outline_doc_ids = ?,
                outline_generated_at = CURRENT_TIMESTAMP, proposal_outline_status = 'done',
                proposal_outline_error = NULL
            WHERE id = ?
        """, (json.dumps(outline, ensure_ascii=False), json.dumps(ids), ai_tender_id))
        conn.commit()
        conn.close()
    except Exception as exc:  # noqa: BLE001 - store it so the UI can show it
        error = str(exc.detail) if isinstance(exc, HTTPException) else f"Outline generation failed: {exc}"
        conn = db()
        conn.execute(
            "UPDATE ai_tenders SET proposal_outline_status = 'failed', proposal_outline_error = ? WHERE id = ?",
            (error[:400], ai_tender_id),
        )
        conn.commit()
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
_startup_conn = db()
try:
    _fill_missing_text(_startup_conn)
finally:
    _startup_conn.close()
