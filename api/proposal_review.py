"""Steps 6 and 7 of turning tender documents into a proposal.

Step 6 – Check (background job, on the SAVED proposal):
  - coverage: every requirement of the Step 3 compliance matrix is answered somewhere in the
    proposal or the filled forms (answered / partly / missing, and where);
  - unsupported claims: statements about GREEN that the library doesn't back up;
  - company documents: certificates, licences, financial statements… with their dates; expiry is
    decided here in code against today and the submission deadline, not by the AI;
  - signature / stamp checklist: built in code from the signature and stamp blanks found in the
    agency's forms and the tender's sign/stamp rules. Ticks are saved per item.

Step 7 – Review:
  the preparer (Kowsalya) reviews in the editor and sends the proposal to Technical review (S09);
  the editor is locked while it is there. A reviewer who did not prepare it (today: Bernard)
  approves it or returns it with comments. Saving changes after approval needs a new review.
"""
import asyncio
import hashlib
import json
import os
import re
from datetime import date, datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api import form_filler
from api import tender_documents as td
from api.auth import get_current_user
from api.proposal_draft import FILLED_DIR, _library_block, _form_documents

router = APIRouter()

_obj, _arr, _STR = td._obj, td._arr, td._STR

REVIEW_STATUSES = ("technical_review", "returned", "approved")


def init_table() -> None:
    conn = td.db()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_tenders)")}
    for column, ddl in (
        ("proposal_check", "TEXT"),             # JSON result of Step 6
        ("proposal_check_status", "TEXT"),      # NULL | running | done | failed
        ("proposal_check_error", "TEXT"),
        ("proposal_checked_at", "TIMESTAMP"),
        ("signature_checklist_done", "TEXT"),   # JSON list of ticked checklist keys
        ("review_status", "TEXT"),              # NULL (preparer reviewing) | technical_review | returned | approved
        ("review_submitted_at", "TIMESTAMP"),
        ("review_submitted_note", "TEXT"),
        ("technical_reviewer_id", "INTEGER"),
        ("technical_reviewed_at", "TIMESTAMP"),
        ("technical_review_note", "TEXT"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE ai_tenders ADD COLUMN {column} {ddl}")
    conn.execute(
        "UPDATE ai_tenders SET proposal_check_status = 'failed', "
        "proposal_check_error = 'Interrupted by a backend restart, run it again' "
        "WHERE proposal_check_status = 'running'"
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- helpers

def _html_text(html: str) -> str:
    html = re.sub(r"<h([1-4])[^>]*>", lambda m: "\n" + "#" * int(m.group(1)) + " ", html or "")
    html = re.sub(r"</(p|h\d|li|tr)>|<br\s*/?>", "\n", html)
    html = re.sub(r"</t[dh]>", " | ", html)
    html = re.sub(r"<img[^>]*>", "", html)
    from html import unescape
    text = unescape(re.sub(r"<[^>]+>", "", html))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def _parse_day(value: str) -> Optional[date]:
    """'2026-12-13', '13-Dec-2026 07:00 (GMT 0.00)' (UNGM), '13 Dec 2026', '13 December 2026', '13/12/2026'."""
    value = (value or "").strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2}|\d{1,2}[- ][A-Za-z]+[- ]\d{4}|\d{1,2}/\d{1,2}/\d{4})", value)
    if not m:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d %B %Y", "%d-%B-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(m.group(1), fmt).date()
        except ValueError:
            continue
    return None


def _key(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _proposal_version(row) -> str:
    """Changes whenever the saved proposal changes."""
    return hashlib.sha1((row["proposal_html"] or "").encode()).hexdigest()[:16]


# ---------------------------------------------------------------- AI checks

COVERAGE_SCHEMA = _obj({
    "items": _arr(_obj({
        "id": _STR,
        "status": {"type": "string", "enum": ["answered", "partly", "missing"]},
        "where": _STR,
        "note": _STR,
    })),
})

COVERAGE_SYSTEM = (
    "You check a bid before submission. You get our proposal text, the text of the agency forms we "
    "filled in, and the tender's requirements (compliance matrix). For EVERY requirement id, decide "
    "whether our submission answers it:\n"
    "- answered: the proposal or a filled form clearly responds to it (states compliance, gives the "
    "information, or says the requested document is attached);\n"
    "- partly: it is touched on but something the requirement asks for is missing, or it is only a "
    "placeholder / '[TO PROVIDE]' note / blank form field;\n"
    "- missing: nothing in the submission responds to it.\n"
    "where = the proposal section heading or form (and field) that answers it, '' if missing. "
    "note = for partly/missing, exactly what is still needed (short); '' if answered. Return one "
    "item per requirement id, in order."
)

CLAIMS_SCHEMA = _obj({
    "unsupported_claims": _arr(_obj({
        "quote": _STR,
        "section": _STR,
        "problem": {"type": "string", "enum": ["not_in_library", "contradicts_library", "overstated"]},
        "explanation": _STR,
        "fix": _STR,
    })),
    "company_documents": _arr(_obj({
        "document": _STR,
        "in_library": {"type": "boolean"},
        "library_ref": _STR,
        "issue_date": _STR,
        "expiry_date": _STR,
        "period_covered": _STR,
        "tender_requirement": _STR,
        "too_old_for_tender": {"type": "boolean"},
        "note": _STR,
    })),
})

CLAIMS_SYSTEM = (
    "You fact-check a bid by GREEN Limited before submission. The GREEN library is the only evidence "
    "of what is true about GREEN.\n"
    "1) unsupported_claims: find every statement in the proposal about GREEN (or its JV partner) - "
    "projects, numbers of projects, capacities, values, years, clients, people and their "
    "qualifications/experience, equipment, certifications (ISO etc.), licences, financial figures, "
    "systems and policies - that the library does not support. problem: not_in_library (no evidence), "
    "contradicts_library (library says something different - give the library's version), overstated "
    "(goes beyond the evidence, e.g. 'over 100 projects' when the library says 60, or 'all' / "
    "'always' / 'leading'). quote = the exact words from the proposal; section = its heading; fix = "
    "the corrected wording or what evidence to add. Ignore statements about the buyer or the tender, "
    "commitments about the future (e.g. 'we will provide'), text in [square brackets] (notes to the "
    "team) and the standard annexes themselves. Don't flag a claim that IS in the library.\n"
    "2) company_documents: list every company document in the library or referred to in the proposal "
    "that has a date or validity: certificates of registration/incorporation, trade or business "
    "licences, tax/VAT certificates, ISO or other certificates, insurance, audited financial "
    "statements, bank statements, reference letters, completion certificates, CVs. Include documents "
    "the tender requires that the library does NOT have (in_library false). For each: "
    "issue_date and expiry_date as YYYY-MM-DD ('' if not shown), period_covered (e.g. 'FY24'), "
    "tender_requirement = what the tender asks for that document (e.g. 'audited accounts for the last "
    "2 years') or ''; too_old_for_tender = true when it doesn't meet that requirement as of the "
    "submission deadline (e.g. accounts for FY22-FY24 when the last two years are 2025 and 2026). "
    "note = anything to act on. Today's date and the submission deadline are given."
)


async def _ai_checks(row, html: str, analysis: dict, forms_text: str) -> tuple[dict, dict]:
    proposal = _html_text(html)
    reqs = [{"id": f"R{i + 1}", "requirement": r.get("requirement"), "obligation": r.get("obligation"),
             "answered_by": r.get("answered_by")} for i, r in enumerate(analysis.get("requirements") or [])]
    proposal_block = {"type": "document", "title": "Our proposal (saved version)",
                      "source": {"type": "text", "media_type": "text/plain", "data": proposal or "(empty)"},
                      "cache_control": {"type": "ephemeral"}}
    coverage = td._claude_json(
        COVERAGE_SYSTEM,
        [proposal_block,
         {"type": "document", "title": "Agency forms we filled in",
          "source": {"type": "text", "media_type": "text/plain", "data": forms_text or "(no forms filled)"}},
         {"type": "text", "text": "Requirements:\n" + json.dumps(reqs, ensure_ascii=False)
          + "\n\nCheck that every requirement is answered."}],
        COVERAGE_SCHEMA, effort="medium", max_tokens=64000,
    ) if reqs else asyncio.sleep(0, {"items": []})
    rules = analysis.get("tender_rules") or {}
    claims = td._claude_json(
        CLAIMS_SYSTEM,
        [_library_block(), proposal_block,
         {"type": "text", "text": f"Today: {date.today().isoformat()}. Submission deadline: {row['deadline'] or 'unknown'}."
          + "\nRules of the tender: " + json.dumps(rules, ensure_ascii=False)[:6000]
          + "\n\nFact-check the proposal and list the company documents."}],
        CLAIMS_SCHEMA, effort="high", max_tokens=64000,
    )
    return await asyncio.gather(coverage, claims)


# ---------------------------------------------------------------- checklist + expiry (code)

SIGN_KIND = (("stamp", re.compile(r"\b(stamp|seal)\b", re.I)), ("initials", re.compile(r"\binitial", re.I)),
             ("witness", re.compile(r"\bwitness", re.I)), ("signature", re.compile(r"\bsign", re.I)))


def _kind(text: str) -> str:
    return next((k for k, rx in SIGN_KIND if rx.search(text)), "signature")


def _signature_checklist(conn, row, analysis: dict) -> list[dict]:
    items = []
    # 1. signature / stamp blanks in the agency's own form files
    for doc in _form_documents(conn, row["id"], analysis):
        ext = os.path.splitext(doc["name"])[1].lower()
        try:
            with open(os.path.join(td.DOCS_DIR, str(row["id"]), doc["stored_name"]), "rb") as f:
                slots = form_filler.find_slots(f.read(), ext)
        except Exception:  # noqa: BLE001 - not fillable: covered by the forms list below
            continue
        for s in slots:
            if s["signature"]:
                what = s["label"] or s["placeholder"]
                items.append({"key": _key("slot", doc["id"], s["id"]), "document": doc["name"],
                              "where": s["heading"], "what": what.strip(" :_"), "kind": _kind(what),
                              "source": "Blank in the form"})
    # 2. forms that must be signed (Tender Brief's forms list), when the file itself had no blank for it
    have = {i["document"] for i in items}
    for f in analysis.get("forms", []):
        if f.get("signature_required") and f.get("document") not in have:
            items.append({"key": _key("form", f.get("name")), "document": f.get("document") or "",
                          "where": f.get("name") or "", "what": "Sign and stamp " + (f.get("name") or "the form"),
                          "kind": "signature", "source": f"Tender: {f.get('document')}, {f.get('page')}".strip(", ")})
    # 3. the tender's own sign / stamp / initial rules
    rules = (analysis.get("tender_rules") or {}).get("format_requirements") or []
    for r in rules:
        if re.search(r"\b(sign|stamp|seal|initial)", r.get("rule", ""), re.I):
            items.append({"key": _key("rule", r.get("rule")), "document": "Whole submission",
                          "where": "Rules of the tender", "what": r.get("rule"), "kind": _kind(r.get("rule", "")),
                          "source": r.get("source") or "Tender"})
    return items


def _document_status(doc: dict, deadline: Optional[date]) -> str:
    if not doc.get("in_library", True):
        return "missing"
    expiry = _parse_day(doc.get("expiry_date", ""))
    today = date.today()
    if expiry and expiry < today:
        return "expired"
    if expiry and deadline and expiry < deadline:
        return "expires_before_deadline"
    if doc.get("too_old_for_tender"):
        return "too_old_for_tender"
    return "valid" if expiry else "no_expiry_shown"


# ---------------------------------------------------------------- job

def _forms_text(conn, row, analysis: dict) -> str:
    parts = []
    for doc in _form_documents(conn, row["id"], analysis):
        ext = os.path.splitext(doc["name"])[1].lower()
        path = os.path.join(td.DOCS_DIR, str(row["id"]), FILLED_DIR, f"{doc['id']}{ext}")
        if os.path.isfile(path):
            with open(path, "rb") as f:
                text = td._extract_text(f.read(), ext) or ""
            parts.append(f"=== {doc['name']} (filled) ===\n{text[:150_000]}")
    return "\n\n".join(parts)


async def _check_job(ai_tender_id: int) -> None:
    """Background job: runs all four checks and stores the result. Never raises."""
    try:
        conn = td.db()
        try:
            row = conn.execute("SELECT * FROM ai_tenders WHERE id = ?", (ai_tender_id,)).fetchone()
            analysis = json.loads(row["documents_analysis"] or "{}")
            forms_text = _forms_text(conn, row, analysis)
            checklist = _signature_checklist(conn, row, analysis)
        finally:
            conn.close()
        result = await run_check(row, row["proposal_html"] or "", analysis, forms_text)
        result["signature_checklist"] = checklist
        conn = td.db()
        conn.execute(
            "UPDATE ai_tenders SET proposal_check = ?, proposal_check_status = 'done', proposal_check_error = NULL, "
            "proposal_checked_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(result, ensure_ascii=False), ai_tender_id),
        )
        conn.commit()
        conn.close()
    except Exception as exc:  # noqa: BLE001
        error = str(exc.detail) if isinstance(exc, HTTPException) else f"Check failed: {exc}"
        conn = td.db()
        conn.execute("UPDATE ai_tenders SET proposal_check_status = 'failed', proposal_check_error = ? WHERE id = ?",
                     (error[:400], ai_tender_id))
        conn.commit()
        conn.close()


async def run_check(row, html: str, analysis: dict, forms_text: str) -> dict:
    coverage, claims = await _ai_checks(row, html, analysis, forms_text)
    reqs = analysis.get("requirements") or []
    by_id = {c.get("id"): c for c in coverage.get("items", [])}
    cov = []
    for i, r in enumerate(reqs):
        c = by_id.get(f"R{i + 1}") or {"status": "missing", "where": "", "note": "Not checked"}
        cov.append({"id": f"R{i + 1}", "requirement": r.get("requirement"), "obligation": r.get("obligation"),
                    "status": c.get("status"), "where": c.get("where", ""), "note": c.get("note", "")})
    deadline = _parse_day(row["deadline"] or "")
    docs = [{**d, "status": _document_status(d, deadline)} for d in claims.get("company_documents", [])]
    return {
        "proposal_version": hashlib.sha1(html.encode()).hexdigest()[:16],
        "coverage": cov,
        "unsupported_claims": claims.get("unsupported_claims", []),
        "company_documents": docs,
        "deadline": deadline.isoformat() if deadline else None,
    }


# ---------------------------------------------------------------- endpoints: Step 6

def _check_out(row) -> dict:
    check = json.loads(row["proposal_check"]) if row["proposal_check"] else None
    return {
        "check": check,
        "checked_at": row["proposal_checked_at"],
        # the proposal was saved again after this check
        "outdated": bool(check) and check.get("proposal_version") != _proposal_version(row),
        "status": row["proposal_check_status"],
        "error": row["proposal_check_error"],
        "signature_done": json.loads(row["signature_checklist_done"] or "[]"),
    }


@router.get("/{ai_tender_id}/proposal-check")
async def get_proposal_check(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    conn = td.db()
    try:
        return _check_out(td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


@router.post("/{ai_tender_id}/proposal-check", status_code=202)
async def start_proposal_check(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """Checks the SAVED proposal in the background (1-3 min). Poll GET until status isn't 'running'."""
    conn = td.db()
    try:
        row = td._owned(conn, ai_tender_id, current_user)
        if not row["proposal_html"]:
            raise HTTPException(400, "Save the proposal first – the check reads the saved version.")
        if not json.loads(row["documents_analysis"] or "{}").get("requirements"):
            raise HTTPException(400, "Run 'Analyse documents' first – the check needs its requirement list.")
        started = conn.execute(
            "UPDATE ai_tenders SET proposal_check_status = 'running', proposal_check_error = NULL "
            "WHERE id = ? AND COALESCE(proposal_check_status, '') <> 'running'", (ai_tender_id,),
        ).rowcount
        conn.commit()
        if started:
            task = asyncio.create_task(_check_job(ai_tender_id))
            td._running_jobs.add(task)
            task.add_done_callback(td._running_jobs.discard)
        return _check_out(td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


class ChecklistTick(BaseModel):
    key: str = Field(..., max_length=40)
    done: bool


@router.put("/{ai_tender_id}/proposal-check/signatures")
async def tick_signature(ai_tender_id: int, request: ChecklistTick, current_user: dict = Depends(get_current_user)):
    conn = td.db()
    try:
        row = td._owned(conn, ai_tender_id, current_user)
        done = set(json.loads(row["signature_checklist_done"] or "[]"))
        (done.add if request.done else done.discard)(request.key)
        conn.execute("UPDATE ai_tenders SET signature_checklist_done = ? WHERE id = ?",
                     (json.dumps(sorted(done)), ai_tender_id))
        conn.commit()
        return _check_out(td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


# ---------------------------------------------------------------- endpoints: Step 7

def _review_out(conn, row) -> dict:
    reviewer = None
    if row["technical_reviewer_id"]:
        u = conn.execute("SELECT username, full_name FROM users WHERE id = ?", (row["technical_reviewer_id"],)).fetchone()
        reviewer = (u["full_name"] or u["username"]) if u else None
    return {
        "status": row["review_status"],            # null = preparer reviewing in the editor
        "submitted_at": row["review_submitted_at"],
        "submitted_note": row["review_submitted_note"],
        "reviewer": reviewer,
        "reviewed_at": row["technical_reviewed_at"],
        "review_note": row["technical_review_note"],
    }


@router.get("/{ai_tender_id}/review")
async def get_review(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    conn = td.db()
    try:
        return _review_out(conn, td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


class SubmitReview(BaseModel):
    note: str = Field("", max_length=2000)


@router.post("/{ai_tender_id}/review/submit")
async def submit_for_technical_review(ai_tender_id: int, request: SubmitReview,
                                      current_user: dict = Depends(get_current_user)):
    """Preparer's review is done: send the saved proposal to Technical review (S09)."""
    conn = td.db()
    try:
        row = td._owned(conn, ai_tender_id, current_user)
        if not row["proposal_html"]:
            raise HTTPException(400, "Save the proposal first.")
        if row["review_status"] == "technical_review":
            raise HTTPException(409, "Already with Technical review.")
        conn.execute(
            "UPDATE ai_tenders SET review_status = 'technical_review', review_submitted_at = CURRENT_TIMESTAMP, "
            "review_submitted_note = ?, technical_reviewer_id = NULL, technical_reviewed_at = NULL, "
            "technical_review_note = NULL WHERE id = ?",
            (request.note.strip() or None, ai_tender_id),
        )
        conn.commit()
        return _review_out(conn, td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


@router.post("/{ai_tender_id}/review/withdraw")
async def withdraw_from_review(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """Preparer takes the proposal back from Technical review to keep editing."""
    conn = td.db()
    try:
        row = td._owned(conn, ai_tender_id, current_user)
        if row["review_status"] != "technical_review":
            raise HTTPException(409, "It isn't with Technical review.")
        conn.execute("UPDATE ai_tenders SET review_status = NULL WHERE id = ?", (ai_tender_id,))
        conn.commit()
        return _review_out(conn, td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


def _check_summary(row) -> Optional[dict]:
    if not row["proposal_check"]:
        return None
    c = json.loads(row["proposal_check"])
    cov = c.get("coverage", [])
    return {
        "outdated": c.get("proposal_version") != _proposal_version(row),
        "requirements": len(cov),
        "missing_mandatory": sum(1 for x in cov if x["status"] == "missing" and x.get("obligation") == "mandatory"),
        "partly": sum(1 for x in cov if x["status"] == "partly"),
        "unsupported_claims": len(c.get("unsupported_claims", [])),
        "document_problems": sum(1 for d in c.get("company_documents", []) if d["status"] in
                                 ("missing", "expired", "expires_before_deadline", "too_old_for_tender")),
    }


def _reviewable(conn, ai_tender_id: int, user: dict):
    row = conn.execute(
        "SELECT ai.*, u.username AS moved_by_username, u.full_name AS moved_by_name FROM ai_tenders ai "
        "JOIN users u ON u.id = ai.moved_by_user_id WHERE ai.id = ?", (ai_tender_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "AI tender not found")
    if row["moved_by_user_id"] == user["id"]:
        raise HTTPException(403, "The person who prepared a proposal can't do its technical review.")
    return row


@router.get("/reviews/technical")
async def list_technical_reviews(current_user: dict = Depends(get_current_user)):
    """Proposals waiting for Technical review (S09) that this user did not prepare."""
    conn = td.db()
    try:
        rows = conn.execute(
            "SELECT ai.*, u.username AS moved_by_username, u.full_name AS moved_by_name FROM ai_tenders ai "
            "JOIN users u ON u.id = ai.moved_by_user_id "
            "WHERE ai.review_status = 'technical_review' AND ai.moved_by_user_id <> ? ORDER BY ai.review_submitted_at",
            (current_user["id"],),
        ).fetchall()
        return [{
            "id": r["id"], "title": r["title"], "agency": r["agency"], "reference": r["reference"],
            "deadline": r["deadline"], "prepared_by": r["moved_by_name"] or r["moved_by_username"],
            "submitted_at": r["review_submitted_at"], "submitted_note": r["review_submitted_note"],
            "check": _check_summary(r),
        } for r in rows]
    finally:
        conn.close()


@router.get("/reviews/technical/{ai_tender_id}")
async def get_technical_review(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """The proposal (read-only) and its Step 6 check, for the reviewer."""
    conn = td.db()
    try:
        row = _reviewable(conn, ai_tender_id, current_user)
        return {
            "id": row["id"], "title": row["title"], "agency": row["agency"], "reference": row["reference"],
            "deadline": row["deadline"], "prepared_by": row["moved_by_name"] or row["moved_by_username"],
            "proposal_html": row["proposal_html"] or "",
            "check": _check_out(row),
            "review": _review_out(conn, row),
        }
    finally:
        conn.close()


class ReviewDecision(BaseModel):
    decision: Literal["approve", "return"]
    note: str = Field("", max_length=4000)


@router.post("/reviews/technical/{ai_tender_id}")
async def decide_technical_review(ai_tender_id: int, request: ReviewDecision,
                                  current_user: dict = Depends(get_current_user)):
    conn = td.db()
    try:
        row = _reviewable(conn, ai_tender_id, current_user)
        if row["review_status"] != "technical_review":
            raise HTTPException(409, "This proposal isn't waiting for Technical review any more.")
        if request.decision == "return" and not request.note.strip():
            raise HTTPException(400, "Say what needs to change when returning it.")
        conn.execute(
            "UPDATE ai_tenders SET review_status = ?, technical_reviewer_id = ?, technical_reviewed_at = CURRENT_TIMESTAMP, "
            "technical_review_note = ? WHERE id = ?",
            ("approved" if request.decision == "approve" else "returned", current_user["id"],
             request.note.strip() or None, ai_tender_id),
        )
        conn.commit()
        return _review_out(conn, _reviewable(conn, ai_tender_id, current_user))
    finally:
        conn.close()


def assert_editable(row) -> Optional[str]:
    """Used when saving the proposal: locked while with Technical review. Returns the new review
    status to store (approval is cleared by a change)."""
    status = row["review_status"] if "review_status" in row.keys() else None
    if status == "technical_review":
        raise HTTPException(409, "The proposal is with Technical review – use 'Take back to edit' first.")
    return None if status == "approved" else status


init_table()
