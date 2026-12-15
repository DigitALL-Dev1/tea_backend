"""AI Tenders API - approved tenders moved into the AI processing queue.

Kowsalya clicks "Move to AI for processing" on an approved tender; its stored UNGM data
(including the plain-text `ai_context`) is copied into the `ai_tenders` table with
status 'queued'. An AI worker can later pick up queued rows, write `ai_result` and set
the status to 'done' (or 'error').
"""
import html
import json
import os
import sqlite3
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.auth import get_current_user

router = APIRouter()

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "auth.db")


def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_ai_tenders_table():
    conn = get_db_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ai_tenders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            approved_tender_id INTEGER UNIQUE NOT NULL,
            tender_notice_id TEXT NOT NULL,
            title TEXT,
            agency TEXT,
            notice_type TEXT,
            reference TEXT,
            countries TEXT,
            deadline TEXT,
            url TEXT,
            ai_context TEXT,                 -- full notice text sent to the AI
            status TEXT DEFAULT 'queued',    -- queued | processing | done | error
            ai_result TEXT,                  -- AI output, written by the processing step
            error TEXT,
            moved_by_user_id INTEGER NOT NULL,
            moved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            processed_at TIMESTAMP,
            FOREIGN KEY (approved_tender_id) REFERENCES approved_tenders (id),
            FOREIGN KEY (moved_by_user_id) REFERENCES users (id),
            CHECK (status IN ('queued', 'processing', 'done', 'error'))
        )
    """)
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(ai_tenders)")}
    for column, ddl in (
        ("proposal_html", "TEXT"),          # proposal document (HTML), AI-generated then user-edited
        ("proposal_source", "TEXT"),        # template | ai | user
        ("proposal_updated_at", "TIMESTAMP"),
        ("proposal_cover", "TEXT"),         # JSON: cover page text the user edited (see ProposalCover)
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE ai_tenders ADD COLUMN {column} {ddl}")
    # Steps 3-5 (approve/edit outline, fill forms + draft, check & review) were removed: drop their columns.
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(ai_tenders)")}
    for column in (
        "outline_approved_at", "outline_approved_by",
        "proposal_draft", "proposal_draft_status", "proposal_draft_error", "proposal_drafted_at",
        "proposal_check", "proposal_check_status", "proposal_check_error", "proposal_checked_at",
        "signature_checklist_done", "review_status", "review_submitted_at", "review_submitted_note",
        "technical_reviewer_id", "technical_reviewed_at", "technical_review_note",
    ):
        if column in existing:
            conn.execute(f"ALTER TABLE ai_tenders DROP COLUMN {column}")
    conn.commit()
    conn.close()


def _esc(value: Optional[str]) -> str:
    return html.escape(value or "")


ANNEXES_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates", "standard_annexes.html")


def standard_annexes() -> str:
    """GREEN's standard annexes (project references, CVs, certificates, financials...), built from
    the reference proposal PDF by tools/build_annexes.py. Read on each call so a rebuilt file is
    picked up without a restart. Empty if the file is missing."""
    try:
        with open(ANNEXES_PATH, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


class MoveToAiRequest(BaseModel):
    approved_tender_id: int


class AiTenderResponse(BaseModel):
    id: int
    approved_tender_id: int
    tender_notice_id: str
    title: Optional[str]
    agency: Optional[str]
    notice_type: Optional[str]
    reference: Optional[str]
    countries: Optional[str]
    deadline: Optional[str]
    url: Optional[str]
    status: str
    ai_result: Optional[str]
    error: Optional[str]
    moved_by_username: str
    moved_at: Optional[str]
    processed_at: Optional[str]


SELECT_SQL = """
    SELECT ai.*, u.username AS moved_by_username
    FROM ai_tenders ai
    JOIN users u ON ai.moved_by_user_id = u.id
"""


@router.post("", response_model=AiTenderResponse, status_code=201)
async def move_to_ai(request: MoveToAiRequest, current_user: dict = Depends(get_current_user)):
    """Copy an approved tender into the AI processing queue."""
    conn = get_db_connection()
    try:
        at = conn.execute(
            "SELECT * FROM approved_tenders WHERE id = ?", (request.approved_tender_id,)
        ).fetchone()
        if not at:
            raise HTTPException(status_code=404, detail="Approved tender not found")
        if current_user["id"] not in (at["requested_by_user_id"], at["approved_by_user_id"]):
            raise HTTPException(status_code=403, detail="You don't have access to this tender")
        if at["fetch_status"] != "ok":
            raise HTTPException(
                status_code=400,
                detail="Tender details are not loaded yet. Refresh from UNGM first.",
            )
        if conn.execute(
            "SELECT 1 FROM ai_tenders WHERE approved_tender_id = ?", (at["id"],)
        ).fetchone():
            raise HTTPException(status_code=409, detail="Tender is already in AI processing")

        cursor = conn.execute("""
            INSERT INTO ai_tenders (
                approved_tender_id, tender_notice_id, title, agency, notice_type,
                reference, countries, deadline, url, ai_context, moved_by_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            at["id"], at["tender_notice_id"], at["title"], at["agency"], at["notice_type"],
            at["reference"], at["countries"], at["deadline"], at["url"], at["ai_context"],
            current_user["id"],
        ))
        conn.commit()
        row = conn.execute(SELECT_SQL + " WHERE ai.id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@router.get("", response_model=List[AiTenderResponse])
async def list_ai_tenders(current_user: dict = Depends(get_current_user)):
    """Tenders the current user moved to AI processing (newest first)."""
    conn = get_db_connection()
    rows = conn.execute(
        SELECT_SQL + " WHERE ai.moved_by_user_id = ? ORDER BY ai.moved_at DESC",
        (current_user["id"],),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


class ProposalCover(BaseModel):
    """Text on the proposal's cover page; empty fields fall back to the tender's data."""
    reference: str = ""
    title: str = ""
    proposal_type: str = ""
    presented_to: str = ""
    proposed_by: str = ""


class AiTenderDetailResponse(AiTenderResponse):
    proposal_html: str
    proposal_source: str
    proposal_updated_at: Optional[str]
    proposal_cover: ProposalCover


class ProposalUpdate(BaseModel):
    proposal_html: str
    proposal_cover: Optional[ProposalCover] = None  # omitted = keep the saved cover


def _get_owned(conn: sqlite3.Connection, ai_tender_id: int, user_id: int) -> sqlite3.Row:
    row = conn.execute(SELECT_SQL + " WHERE ai.id = ?", (ai_tender_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="AI tender not found")
    if row["moved_by_user_id"] != user_id:
        raise HTTPException(status_code=403, detail="You don't have access to this tender")
    return row


def _default_cover(d: dict) -> dict:
    return {
        "reference": d.get("reference") or "",
        "title": d.get("title") or "",
        "proposal_type": "Technical Proposal",
        "presented_to": d.get("agency") or "",
        "proposed_by": "GREEN Limited",
    }


def _detail(row: sqlite3.Row) -> dict:
    d = dict(row)
    if not d.get("proposal_html"):
        d["proposal_html"] = ""  # empty until the user writes or inserts something
        d["proposal_source"] = "template"
    try:
        saved = json.loads(d.get("proposal_cover") or "{}")
    except ValueError:
        saved = {}
    # saved values win; blanks fall back to the tender's own data
    d["proposal_cover"] = {k: (saved.get(k) or v) for k, v in _default_cover(d).items()}
    return d


@router.get("/standard-annexes")
async def get_standard_annexes(current_user: dict = Depends(get_current_user)):
    """The standard annexes as editor HTML, to insert into a proposal that was saved before they
    were part of the template. (Declared before /{ai_tender_id} so the path isn't taken as an id.)"""
    content = standard_annexes()
    if not content:
        raise HTTPException(status_code=404, detail="Standard annexes are not set up on the server")
    return {"html": content}


@router.get("/{ai_tender_id}", response_model=AiTenderDetailResponse)
async def get_ai_tender(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """One AI tender with its proposal document (a starter template until one is saved)."""
    conn = get_db_connection()
    try:
        return _detail(_get_owned(conn, ai_tender_id, current_user["id"]))
    finally:
        conn.close()


@router.put("/{ai_tender_id}/proposal", response_model=AiTenderDetailResponse)
async def save_proposal(
    ai_tender_id: int,
    request: ProposalUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Save the user's edited proposal."""
    if len(request.proposal_html) > 5_000_000:
        raise HTTPException(status_code=413, detail="Proposal is too large")
    conn = get_db_connection()
    try:
        row = _get_owned(conn, ai_tender_id, current_user["id"])
        conn.execute("""
            UPDATE ai_tenders
            SET proposal_html = ?, proposal_source = 'user', proposal_updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (request.proposal_html, ai_tender_id))
        if request.proposal_cover is not None:
            conn.execute(
                "UPDATE ai_tenders SET proposal_cover = ? WHERE id = ?",
                (json.dumps(request.proposal_cover.model_dump(), ensure_ascii=False), ai_tender_id),
            )
        conn.commit()
        return _detail(_get_owned(conn, ai_tender_id, current_user["id"]))
    finally:
        conn.close()


init_ai_tenders_table()
