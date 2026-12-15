"""S09 Submission: once S08's cost sheet is approved by the CEO, Kowsalya moves the tender to
Submission. There she records the outcome - win or loss - and any lessons for next time, e.g.
"Our price was 8% higher than the winner."
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api import tender_documents as td
from api.auth import get_current_user

router = APIRouter()


def db():
    return td.db()


def init_table():
    conn = db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS s09_submissions (
            ai_tender_id INTEGER PRIMARY KEY REFERENCES ai_tenders (id) ON DELETE CASCADE,
            started_at TIMESTAMP,
            started_by TEXT,
            result TEXT,
            result_recorded_at TIMESTAMP,
            result_recorded_by TEXT,
            lessons_learned TEXT
        )
    """)
    conn.commit()
    conn.close()


init_table()


def _get_row(conn, ai_tender_id: int):
    return conn.execute("SELECT * FROM s09_submissions WHERE ai_tender_id = ?", (ai_tender_id,)).fetchone()


def _state_out(row) -> dict:
    if row is None:
        return {
            "started": False, "started_at": None, "started_by": None,
            "result": None, "result_recorded_at": None, "result_recorded_by": None,
            "lessons_learned": "",
        }
    return {
        "started": row["started_at"] is not None,
        "started_at": row["started_at"],
        "started_by": row["started_by"],
        "result": row["result"],
        "result_recorded_at": row["result_recorded_at"],
        "result_recorded_by": row["result_recorded_by"],
        "lessons_learned": row["lessons_learned"] or "",
    }


@router.post("/{ai_tender_id}/submission/start")
async def start_submission(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """"Move to submission": opens this stage for the tender (safe to call again). The S08 cost
    sheet must already be approved by the CEO."""
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        ceo = conn.execute(
            "SELECT ceo_status FROM s08_quotes WHERE ai_tender_id = ?", (ai_tender_id,)
        ).fetchone()
        if not ceo or ceo["ceo_status"] != "approved":
            raise HTTPException(400, "The cost sheet must be approved by the CEO before moving to submission")
        conn.execute(
            "INSERT INTO s09_submissions (ai_tender_id, started_at, started_by) "
            "VALUES (?, CURRENT_TIMESTAMP, ?) ON CONFLICT(ai_tender_id) DO NOTHING",
            (ai_tender_id, current_user.get("username", "")),
        )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id))
    finally:
        conn.close()


class SubmissionListItem(BaseModel):
    ai_tender_id: int
    title: Optional[str] = None
    agency: Optional[str] = None
    reference: Optional[str] = None
    deadline: Optional[str] = None
    started_at: str
    result: Optional[str] = None


@router.get("/submission", response_model=List[SubmissionListItem])
async def list_submissions(current_user: dict = Depends(get_current_user)):
    """Every tender this user has moved into Submission - for the "Submission" nav item."""
    conn = db()
    try:
        rows = conn.execute(
            """
            SELECT s.ai_tender_id, s.started_at, s.result, t.title, t.agency, t.reference, t.deadline
            FROM s09_submissions s
            JOIN ai_tenders t ON t.id = s.ai_tender_id
            WHERE s.started_at IS NOT NULL AND t.moved_by_user_id = ?
            ORDER BY s.started_at DESC
            """,
            (current_user["id"],),
        ).fetchall()
        return [
            {
                "ai_tender_id": r["ai_tender_id"],
                "title": r["title"], "agency": r["agency"], "reference": r["reference"], "deadline": r["deadline"],
                "started_at": r["started_at"], "result": r["result"],
            }
            for r in rows
        ]
    finally:
        conn.close()


@router.get("/{ai_tender_id}/submission")
async def get_submission(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        return _state_out(_get_row(conn, ai_tender_id))
    finally:
        conn.close()


class SubmissionResultRequest(BaseModel):
    result: str  # 'win' | 'loss'
    lessons_learned: str = ""


@router.put("/{ai_tender_id}/submission/result")
async def set_submission_result(ai_tender_id: int, body: SubmissionResultRequest,
                                 current_user: dict = Depends(get_current_user)):
    """Records the tender's outcome and any lessons for next time. Safe to call again to edit."""
    if body.result not in ("win", "loss"):
        raise HTTPException(400, "result must be 'win' or 'loss'")
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        row = _get_row(conn, ai_tender_id)
        if not row:
            raise HTTPException(400, "Move this tender to submission first")
        conn.execute(
            "UPDATE s09_submissions SET result = ?, result_recorded_at = CURRENT_TIMESTAMP, "
            "result_recorded_by = ?, lessons_learned = ? WHERE ai_tender_id = ?",
            (body.result, current_user.get("username", ""), body.lessons_learned, ai_tender_id),
        )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id))
    finally:
        conn.close()
