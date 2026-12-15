"""The GREEN knowledge base: every CV, certificate, project reference, financial statement,
datasheet and org chart a person has uploaded through the frontend (closing a gap the Step 2
outline found), used to check what each section's "needs" are actually covered by - and what's
still missing - and to draft proposal sections (Step 3) with a real source behind every fact.
Nothing in here is ever pulled in automatically: every item comes from a person, through the
frontend, uploading the actual file.
"""
import asyncio
import base64
import html
import json
import os
import re
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from api import tender_documents as td
from api.auth import get_current_user

router = APIRouter()

_obj, _arr, _STR = td._obj, td._arr, td._STR
NEED_TYPES = td.NEED_TYPES
KB_FILES_DIR = os.path.join(td.BASE_DIR, "kb_files")


def init_table() -> None:
    conn = td.db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS kb_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            role TEXT,
            code TEXT,
            company TEXT,
            title TEXT,
            annex_ref TEXT,
            summary TEXT
        )
    """)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(kb_items)")}
    for column, ddl in (
        ("stored_name", "TEXT"),
        ("original_name", "TEXT"),
        # the item's own full content, extracted from the uploaded file - what Step 3 drafts from
        ("text", "TEXT"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE kb_items ADD COLUMN {column} {ddl}")
    conn.commit()
    conn.close()


def _item_out(row) -> dict:
    d = dict(row)
    d["has_file"] = bool(d.pop("stored_name", None))
    d.pop("original_name", None)
    d.pop("text", None)  # the full content: kept for Step 3 drafting, not sent to this listing
    return d


def _kb_out(conn) -> dict:
    items = conn.execute("SELECT * FROM kb_items ORDER BY type, company, role, code, id").fetchall()
    return {"items": [_item_out(r) for r in items]}


@router.get("")
async def get_knowledge_base(current_user: dict = Depends(get_current_user)):
    """Every item a person has uploaded into the knowledge base so far."""
    conn = td.db()
    try:
        return _kb_out(conn)
    finally:
        conn.close()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _similar(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio() >= 0.6


# Needs of these types rarely name a specific catalog item (e.g. "3 project references"): just
# check the library has at least one, rather than trying to match the wording.
_GENERIC_TYPES = {"PROJECT_REFERENCE", "FINANCIAL_STATEMENT", "ORG_CHART"}


def _match_one(items: list, need: dict):
    """The single kb_items row (or None) that best covers one outline need."""
    ntype = need.get("type")
    same_type = [it for it in items if it["type"] == ntype]
    if ntype in _GENERIC_TYPES:
        return same_type[0] if same_type else None
    key = need.get("role") or need.get("code") or ""
    return next((it for it in same_type if _similar(key, it["role"] or it["code"] or "")), None)


def match_needs(conn, needs: list) -> list:
    """Annotates each outline "need" with whether the knowledge base already covers it."""
    items = conn.execute("SELECT * FROM kb_items").fetchall()
    out = []
    for need in needs:
        match = _match_one(items, need)
        out.append({
            **need,
            "found": bool(match),
            "matched_title": match["title"] if match else None,
            "matched_item_id": match["id"] if match else None,
        })
    return out


def matched_items_for_needs(conn, needs: list) -> list:
    """The distinct kb_items rows (with their full text) that cover a section's needs - what
    Step 3 drafts that section from. Needs with no match are simply left out."""
    items = conn.execute("SELECT * FROM kb_items").fetchall()
    seen: set = set()
    out = []
    for need in needs:
        match = _match_one(items, need)
        if match and match["id"] not in seen:
            seen.add(match["id"])
            out.append(match)
    return out


# ---------------------------------------------------------------- closing a gap: upload straight in

@router.post("/items")
async def upload_knowledge_base_item(
    item_type: str = Form(..., alias="type"),
    role: str = Form(""),
    code: str = Form(""),
    title: str = Form(""),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Kowsalya closes a gap the outline found: uploads the missing CV, certificate, stamp etc.
    straight into the knowledge base, so this and every future outline sees it as covered."""
    if item_type not in NEED_TYPES:
        raise HTTPException(400, f"Unknown type: {item_type}")
    role, code, title = role.strip(), code.strip(), title.strip()
    if not role and not code:
        raise HTTPException(400, "Give a role (for a CV) or a name for the item")
    name = td._safe_name(file.filename or "upload")
    ext = os.path.splitext(name)[1].lower()
    if ext not in td.ALLOWED_EXT:
        raise HTTPException(400, f"File type {ext or '(none)'} is not allowed")
    data = await file.read()
    if len(data) > td.MAX_FILE_BYTES:
        raise HTTPException(413, "File is larger than 50 MB")
    if not data:
        raise HTTPException(400, "File is empty")
    os.makedirs(KB_FILES_DIR, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(KB_FILES_DIR, stored), "wb") as f:
        f.write(data)
    extracted = td._extract_text(data, ext)  # what Step 3 drafts from; None for a picture
    conn = td.db()
    try:
        conn.execute(
            "INSERT INTO kb_items (type, role, code, company, title, annex_ref, summary, stored_name, "
            "original_name, text) VALUES (?, ?, ?, 'GREEN Limited', ?, 'Uploaded', 'Added by Kowsalya "
            "from an outline gap', ?, ?, ?)",
            (item_type, role or None, code or None, title or (role or code), stored, name, extracted),
        )
        conn.commit()
        return _kb_out(conn)
    finally:
        conn.close()


@router.get("/items/{item_id}/file")
async def get_knowledge_base_item_file(item_id: int, current_user: dict = Depends(get_current_user)):
    """Downloads/previews the file behind an uploaded item (not an AI-catalogued library entry)."""
    conn = td.db()
    try:
        row = conn.execute("SELECT * FROM kb_items WHERE id = ?", (item_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row["stored_name"]:
        raise HTTPException(404, "No file for this item")
    path = os.path.join(KB_FILES_DIR, row["stored_name"])
    if not os.path.isfile(path):
        raise HTTPException(404, "File is missing on the server")
    return FileResponse(path, filename=row["original_name"] or row["stored_name"])


@router.get("/items/{item_id}/html")
async def get_knowledge_base_item_html(item_id: int, current_user: dict = Depends(get_current_user)):
    """The item's file as HTML for the proposal editor: Word/PDF/CSV/TXT are converted; a picture
    becomes an embedded <img>."""
    conn = td.db()
    try:
        row = conn.execute("SELECT * FROM kb_items WHERE id = ?", (item_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row["stored_name"]:
        raise HTTPException(404, "No file for this item")
    path = os.path.join(KB_FILES_DIR, row["stored_name"])
    if not os.path.isfile(path):
        raise HTTPException(404, "File is missing on the server")
    name = row["original_name"] or row["stored_name"]
    ext = os.path.splitext(name)[1].lower()
    with open(path, "rb") as f:
        data = f.read()
    if ext in td.IMAGE_TYPES:
        b64 = base64.standard_b64encode(data).decode()
        img = f'<img src="data:{td.IMAGE_TYPES[ext]};base64,{b64}" alt="{html.escape(name)}">'
        return {"name": name, "html": f"<p>{img}</p>"}
    from api.doc_to_html import to_html
    try:
        content = await asyncio.to_thread(to_html, data, ext)
    except Exception as exc:  # noqa: BLE001 - corrupt or unusual file
        raise HTTPException(422, f"Could not read {name}: {exc}"[:300])
    if content is None:
        raise HTTPException(415, f"{ext or 'This'} files can't be added to the editor (Word, PDF, CSV, TXT, images can)")
    if not content.strip():
        raise HTTPException(422, f"No text found in {name} (it may be a scanned PDF)")
    return {"name": name, "html": content}


init_table()
