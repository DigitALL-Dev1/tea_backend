"""S05 – Opt-in & Partners.

Two routers:
- partners_router  (/api/v1/partners)       – the Partner register (team-wide list of partners)
- router           (/api/v1/optin-partners) – the "Opt-in & Partners" stage of each approved tender

Opt-in: as soon as the CEO approves the bid (G1), the AI creates the opt-in card – portal link
(best guess from the UNGM notice links), deadline and any registration requirement it can find in
the tender text – and sends it straight to the CEO for approval (auto_create_optin_card, called
from api.bid_request on approval). The app only tracks the rest by hand:
    pending_ceo (auto) -> CEO approves -> opted_in (date, by whom, screenshot)
There is deliberately no opt-out action: opting out stops agency messages and is a CEO decision
taken outside the app.

Partners (only when the tender needs one):
- AI shortlist from the register, with reasons
- AI-drafted intro email: draft -> pending_ceo -> approved by CEO -> marked sent (sent by hand)
- document checklist per partner
- "confirmed" only with a written confirmation reference; only confirmed partners may be used in the bid
- or "Partner not needed" to close the stage when bidding alone

The CEO is the user who approved the tender (approved_tenders.approved_by_user_id).
Stage complete = opted in AND (partner confirmed OR partner not needed).
"""
import asyncio
import json
import os
import sqlite3
import uuid
from typing import List, Literal, Optional
from urllib.parse import urlparse

import anthropic
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from api.auth import get_current_user
from api.tender_summary import MODEL
import api.approved_tenders  # noqa: F401  (creates approved_tenders)

router = APIRouter()
partners_router = APIRouter()

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "auth.db")

DEFAULT_CHECKLIST = [
    "Company registration certificate",
    "Licences / permits",
    "CVs of key staff",
    "JV / partnership agreement form",
]

# ==================== File uploads (opt-in screenshots, written confirmations) ====================

UPLOAD_ROOT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads")
SCREENSHOT_DIR = os.path.join(UPLOAD_ROOT, "optin_screenshots")
CONFIRMATION_DIR = os.path.join(UPLOAD_ROOT, "partner_confirmations")
os.makedirs(SCREENSHOT_DIR, exist_ok=True)
os.makedirs(CONFIRMATION_DIR, exist_ok=True)

ALLOWED_UPLOAD_EXT = {".png", ".jpg", ".jpeg", ".webp", ".pdf", ".doc", ".docx"}


def _save_upload(file: UploadFile, directory: str, url_prefix: str) -> str:
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_UPLOAD_EXT:
        raise HTTPException(400, f"File type '{ext or 'unknown'}' is not allowed")
    name = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(directory, name), "wb") as out:
        out.write(file.file.read())
    return f"{url_prefix}/{name}"


def db():
    # Autocommit: every statement commits at once, so an HTTPException raised half-way can
    # never leave a write transaction (and a database lock) open.
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_tables():
    conn = db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS partners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company TEXT NOT NULL,
            country TEXT,
            services TEXT,
            contact_name TEXT,
            contact_email TEXT,
            contact_phone TEXT,
            website TEXT,
            documents TEXT,          -- free text: documents on file
            past_work TEXT,          -- free text: work done together before
            notes TEXT,
            created_by_user_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS tender_stage (
            approved_tender_id INTEGER PRIMARY KEY,
            optin_status TEXT NOT NULL DEFAULT 'not_started',
            portal_url TEXT,
            optin_requested_at TIMESTAMP,
            optin_approved_by_user_id INTEGER,
            optin_approved_at TIMESTAMP,
            opted_in_by_user_id INTEGER,
            opted_in_at TIMESTAMP,
            partner_mode TEXT NOT NULL DEFAULT 'undecided',
            partner_not_needed_reason TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (approved_tender_id) REFERENCES approved_tenders (id),
            CHECK (optin_status IN ('not_started', 'pending_ceo', 'opted_in')),
            CHECK (partner_mode IN ('undecided', 'needed', 'not_needed'))
        );

        CREATE TABLE IF NOT EXISTS tender_partners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            approved_tender_id INTEGER NOT NULL,
            partner_id INTEGER NOT NULL,
            ai_score INTEGER,
            ai_reason TEXT,
            email_subject TEXT,
            email_body TEXT,
            email_status TEXT NOT NULL DEFAULT 'none',
            email_approved_by_user_id INTEGER,
            email_approved_at TIMESTAMP,
            email_sent_at TIMESTAMP,
            checklist TEXT,          -- JSON list of document items
            confirmed INTEGER NOT NULL DEFAULT 0,
            confirmation_note TEXT,  -- where the written confirmation is (email date, letter ref)
            confirmed_by_user_id INTEGER,
            confirmed_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (approved_tender_id, partner_id),
            FOREIGN KEY (approved_tender_id) REFERENCES approved_tenders (id),
            FOREIGN KEY (partner_id) REFERENCES partners (id) ON DELETE CASCADE,
            CHECK (email_status IN ('none', 'draft', 'pending_ceo', 'approved', 'sent'))
        );
    """)
    stage_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tender_stage)")}
    if "opted_in_screenshot_path" not in stage_cols:
        conn.execute("ALTER TABLE tender_stage ADD COLUMN opted_in_screenshot_path TEXT")
    if "partner_ai_suggestion" not in stage_cols:
        conn.execute("ALTER TABLE tender_stage ADD COLUMN partner_ai_suggestion TEXT")
    if "partner_ai_reason" not in stage_cols:
        conn.execute("ALTER TABLE tender_stage ADD COLUMN partner_ai_reason TEXT")
    if "optin_registration_note" not in stage_cols:
        conn.execute("ALTER TABLE tender_stage ADD COLUMN optin_registration_note TEXT")
    if "partner_search_summary" not in stage_cols:
        conn.execute("ALTER TABLE tender_stage ADD COLUMN partner_search_summary TEXT")
    for column in ("partner_search_status", "partner_search_error", "partner_search_started_at"):
        if column not in stage_cols:  # status: NULL | running | done | failed
            conn.execute(f"ALTER TABLE tender_stage ADD COLUMN {column} TEXT")
    # a search that was running when the backend stopped will never finish
    conn.execute(
        "UPDATE tender_stage SET partner_search_status = 'failed', "
        "partner_search_error = 'Interrupted by a backend restart, run the search again' "
        "WHERE partner_search_status = 'running'"
    )
    partner_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tender_partners)")}
    if "confirmation_file_path" not in partner_cols:
        conn.execute("ALTER TABLE tender_partners ADD COLUMN confirmation_file_path TEXT")
    register_cols = {r["name"] for r in conn.execute("PRAGMA table_info(partners)")}
    if "source_url" not in register_cols:
        conn.execute("ALTER TABLE partners ADD COLUMN source_url TEXT")
    if "origin" not in register_cols:
        # 'manual' = the partner register (Partners page); 'web' = found by the AI web search for a
        # tender. Web rows live here only so tender_partners and the email chat can point at them.
        conn.execute("ALTER TABLE partners ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual'")
        conn.execute(
            "UPDATE partners SET origin = 'web' WHERE notes = 'Found by AI web search' AND source_url IS NOT NULL"
        )
    if "found_for_tender_id" not in register_cols:
        # A web row belongs to the one tender whose search found it; searches never share rows.
        conn.execute("ALTER TABLE partners ADD COLUMN found_for_tender_id INTEGER")
        conn.execute("""
            UPDATE partners SET found_for_tender_id = (
                SELECT MIN(tp.approved_tender_id) FROM tender_partners tp WHERE tp.partner_id = partners.id)
            WHERE origin = 'web'
        """)
    conn.commit()
    conn.close()


# ==================== Partner register ====================

class PartnerIn(BaseModel):
    company: str = Field(..., min_length=1, max_length=200)
    country: Optional[str] = None
    services: Optional[str] = None
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    website: Optional[str] = None
    documents: Optional[str] = None
    past_work: Optional[str] = None
    notes: Optional[str] = None


PARTNER_FIELDS = list(PartnerIn.model_fields)


def _get_partner(conn, partner_id: int, register_only: bool = False) -> dict:
    row = conn.execute("SELECT * FROM partners WHERE id = ?", (partner_id,)).fetchone()
    if not row or (register_only and row["origin"] != "manual"):
        raise HTTPException(404, "Partner not found")
    return dict(row)


@partners_router.get("")
async def list_partners(current_user: dict = Depends(get_current_user)):
    conn = db()
    rows = conn.execute("""
        SELECT p.*, (SELECT COUNT(*) FROM tender_partners tp WHERE tp.partner_id = p.id) AS tender_count
        FROM partners p WHERE p.origin = 'manual' ORDER BY p.company COLLATE NOCASE
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@partners_router.post("")
async def create_partner(p: PartnerIn, current_user: dict = Depends(get_current_user)):
    data = {k: (v.strip() if isinstance(v, str) else v) for k, v in p.model_dump().items()}
    conn = db()
    cur = conn.execute(
        f"INSERT INTO partners ({', '.join(PARTNER_FIELDS)}, created_by_user_id) "
        f"VALUES ({', '.join('?' for _ in PARTNER_FIELDS)}, ?)",
        [data[k] for k in PARTNER_FIELDS] + [current_user["id"]],
    )
    conn.commit()
    out = _get_partner(conn, cur.lastrowid)
    conn.close()
    return out


@partners_router.put("/{partner_id}")
async def update_partner(partner_id: int, p: PartnerIn, current_user: dict = Depends(get_current_user)):
    data = {k: (v.strip() if isinstance(v, str) else v) for k, v in p.model_dump().items()}
    conn = db()
    _get_partner(conn, partner_id, register_only=True)
    conn.execute(
        f"UPDATE partners SET {', '.join(f'{k} = ?' for k in PARTNER_FIELDS)}, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        [data[k] for k in PARTNER_FIELDS] + [partner_id],
    )
    conn.commit()
    out = _get_partner(conn, partner_id)
    conn.close()
    return out


@partners_router.delete("/{partner_id}")
async def delete_partner(partner_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    _get_partner(conn, partner_id, register_only=True)
    used = conn.execute(
        "SELECT COUNT(*) FROM tender_partners WHERE partner_id = ? AND confirmed = 1", (partner_id,)
    ).fetchone()[0]
    if used:
        conn.close()
        raise HTTPException(409, "This partner is confirmed on a tender and can't be deleted")
    conn.execute("DELETE FROM partners WHERE id = ?", (partner_id,))
    conn.commit()
    conn.close()
    return {"deleted": partner_id}


# ==================== Stage helpers ====================

def _tender(conn, approved_id: int, user: dict) -> dict:
    row = conn.execute("SELECT * FROM approved_tenders WHERE id = ?", (approved_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Approved tender not found")
    if user["id"] not in (row["requested_by_user_id"], row["approved_by_user_id"]):
        raise HTTPException(403, "You don't have access to this tender")
    conn.execute("INSERT OR IGNORE INTO tender_stage (approved_tender_id) VALUES (?)", (approved_id,))
    return dict(row)


def _require_ceo(tender: dict, user: dict):
    if user["id"] != tender["approved_by_user_id"]:
        raise HTTPException(403, "Only the CEO (the approver of this tender) can approve this")


def _tender_partner(conn, tp_id: int, user: dict) -> tuple[dict, dict]:
    row = conn.execute("SELECT * FROM tender_partners WHERE id = ?", (tp_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Partner is not on this tender")
    return dict(row), _tender(conn, row["approved_tender_id"], user)


def _checklist(raw: Optional[str]) -> list:
    try:
        items = json.loads(raw) if raw else None
    except ValueError:
        items = None
    if not items:
        items = [
            {"name": n, "status": "missing", "expiry": "", "name_correct": False,
             "signed": False, "translation": "not_needed", "issuer": ""}
            for n in DEFAULT_CHECKLIST
        ]
    else:
        for it in items:
            it.setdefault("issuer", "")
    return items


def _state(conn, approved_id: int, user: dict) -> dict:
    tender = _tender(conn, approved_id, user)
    conn.commit()
    stage = dict(conn.execute("""
        SELECT ts.*, u1.username AS optin_approved_by, u2.username AS opted_in_by
        FROM tender_stage ts
        LEFT JOIN users u1 ON u1.id = ts.optin_approved_by_user_id
        LEFT JOIN users u2 ON u2.id = ts.opted_in_by_user_id
        WHERE ts.approved_tender_id = ?
    """, (approved_id,)).fetchone())
    rows = conn.execute("""
        SELECT tp.*, p.company, p.country, p.services, p.contact_name, p.contact_email,
               p.contact_phone, p.website, p.source_url,
               u1.username AS email_approved_by, u2.username AS confirmed_by
        FROM tender_partners tp
        JOIN partners p ON p.id = tp.partner_id
        LEFT JOIN users u1 ON u1.id = tp.email_approved_by_user_id
        LEFT JOIN users u2 ON u2.id = tp.confirmed_by_user_id
        WHERE tp.approved_tender_id = ?
        ORDER BY tp.confirmed DESC, tp.ai_score DESC, tp.id
    """, (approved_id,)).fetchall()
    partners = []
    for r in rows:
        d = dict(r)
        d["confirmed"] = bool(d["confirmed"])
        d["checklist"] = _checklist(d["checklist"])
        partners.append(d)

    optin_done = stage["optin_status"] == "opted_in"
    partner_done = stage["partner_mode"] == "not_needed" or any(p["confirmed"] for p in partners)
    return {
        "approved_tender_id": approved_id,
        "stage": stage,
        "partners": partners,
        "is_ceo": user["id"] == tender["approved_by_user_id"],
        "optin_done": optin_done,
        "partner_done": partner_done,
        "complete": optin_done and partner_done,
        "tender_url": tender["url"],
        "tender_deadline": tender.get("deadline"),
        "tender_reference": tender.get("reference"),
    }


# ==================== Stage endpoints ====================

@router.get("/approvals/pending")
async def pending_ceo_approvals(current_user: dict = Depends(get_current_user)):
    """For the CEO: opt-ins and intro emails waiting for approval on tenders they approved."""
    conn = db()
    optins = conn.execute("""
        SELECT at.id AS approved_tender_id, at.title, at.agency, at.tender_notice_id,
               at.reference, at.deadline, ts.portal_url, ts.optin_registration_note,
               ts.optin_requested_at, u.username AS requested_by
        FROM tender_stage ts
        JOIN approved_tenders at ON at.id = ts.approved_tender_id
        JOIN users u ON u.id = at.requested_by_user_id
        WHERE ts.optin_status = 'pending_ceo' AND ts.optin_approved_at IS NULL
          AND at.approved_by_user_id = ?
        ORDER BY ts.optin_requested_at
    """, (current_user["id"],)).fetchall()
    emails = conn.execute("""
        SELECT tp.id AS tender_partner_id, tp.email_subject, tp.email_body,
               at.id AS approved_tender_id, at.title, at.agency,
               p.company, p.country, p.contact_email
        FROM tender_partners tp
        JOIN approved_tenders at ON at.id = tp.approved_tender_id
        JOIN partners p ON p.id = tp.partner_id
        WHERE tp.email_status = 'pending_ceo' AND at.approved_by_user_id = ?
        ORDER BY tp.id
    """, (current_user["id"],)).fetchall()
    conn.close()
    return {"optins": [dict(r) for r in optins], "emails": [dict(r) for r in emails]}


@router.get("/{approved_id}")
async def get_stage(approved_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    out = _state(conn, approved_id, current_user)
    conn.close()
    return out


class StageUpdate(BaseModel):
    portal_url: Optional[str] = None
    partner_mode: Optional[Literal["undecided", "needed", "not_needed"]] = None
    partner_not_needed_reason: Optional[str] = None


@router.put("/{approved_id}")
async def update_stage(approved_id: int, body: StageUpdate, current_user: dict = Depends(get_current_user)):
    conn = db()
    _tender(conn, approved_id, current_user)
    sets = body.model_dump(exclude_unset=True)
    if sets.get("partner_mode") == "not_needed":
        confirmed = conn.execute(
            "SELECT COUNT(*) FROM tender_partners WHERE approved_tender_id = ? AND confirmed = 1",
            (approved_id,),
        ).fetchone()[0]
        if confirmed:
            conn.close()
            raise HTTPException(409, "A partner is already confirmed on this tender")
    if sets:
        conn.execute(
            f"UPDATE tender_stage SET {', '.join(f'{k} = ?' for k in sets)}, updated_at = CURRENT_TIMESTAMP "
            "WHERE approved_tender_id = ?",
            [*(v.strip() if isinstance(v, str) else v for v in sets.values()), approved_id],
        )
        conn.commit()
    out = _state(conn, approved_id, current_user)
    conn.close()
    return out


@router.post("/{approved_id}/optin/screenshot")
async def upload_optin_screenshot(
    approved_id: int,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Attach the screenshot of the Opt In click, required before 'Mark as opted in'."""
    conn = db()
    _tender(conn, approved_id, current_user)
    path = _save_upload(file, SCREENSHOT_DIR, "/uploads/optin_screenshots")
    conn.execute(
        "UPDATE tender_stage SET opted_in_screenshot_path = ?, updated_at = CURRENT_TIMESTAMP "
        "WHERE approved_tender_id = ?",
        (path, approved_id),
    )
    conn.commit()
    out = _state(conn, approved_id, current_user)
    conn.close()
    return out


@router.post("/{approved_id}/optin/{action}")
async def optin_action(
    approved_id: int,
    action: Literal["request_approval", "approve", "mark_opted_in"],
    current_user: dict = Depends(get_current_user),
):
    """Opt-in tracking. There is no opt-out action on purpose (CEO decision, done outside the app)."""
    conn = db()
    tender = _tender(conn, approved_id, current_user)
    stage = conn.execute("SELECT * FROM tender_stage WHERE approved_tender_id = ?", (approved_id,)).fetchone()

    def fail(code, msg):
        conn.close()
        raise HTTPException(code, msg)

    if action == "request_approval":
        if stage["optin_status"] != "not_started":
            fail(409, "Opt-in approval was already requested")
        conn.execute("""UPDATE tender_stage SET optin_status = 'pending_ceo',
                        optin_requested_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                        WHERE approved_tender_id = ?""", (approved_id,))
    elif action == "approve":
        _require_ceo(tender, current_user)
        if stage["optin_status"] != "pending_ceo" or stage["optin_approved_at"]:
            fail(409, "Nothing to approve")
        conn.execute("""UPDATE tender_stage SET optin_approved_by_user_id = ?,
                        optin_approved_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                        WHERE approved_tender_id = ?""", (current_user["id"], approved_id))
    elif action == "mark_opted_in":
        if stage["optin_status"] != "pending_ceo" or not stage["optin_approved_at"]:
            fail(409, "The CEO has to approve the opt-in first")
        if not stage["opted_in_screenshot_path"]:
            fail(409, "Attach a screenshot of the Opt In confirmation first")
        conn.execute("""UPDATE tender_stage SET optin_status = 'opted_in', opted_in_by_user_id = ?,
                        opted_in_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                        WHERE approved_tender_id = ?""", (current_user["id"], approved_id))
    conn.commit()
    out = _state(conn, approved_id, current_user)
    conn.close()
    return out


class AddPartner(BaseModel):
    partner_id: int


@router.post("/{approved_id}/partners")
async def add_partner(approved_id: int, body: AddPartner, current_user: dict = Depends(get_current_user)):
    conn = db()
    _tender(conn, approved_id, current_user)
    _get_partner(conn, body.partner_id, register_only=True)
    conn.execute(
        "INSERT OR IGNORE INTO tender_partners (approved_tender_id, partner_id) VALUES (?, ?)",
        (approved_id, body.partner_id),
    )
    conn.execute("UPDATE tender_stage SET partner_mode = 'needed' WHERE approved_tender_id = ?", (approved_id,))
    conn.commit()
    out = _state(conn, approved_id, current_user)
    conn.close()
    return out


# ---------- AI ----------

SEARCH_PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "delivery_country": {"type": "string", "description": "Country where the work is delivered"},
        "delivery_locations": {
            "type": "array", "items": {"type": "string"},
            "description": "Cities/provinces/sites named in the tender, most specific first",
        },
        "sector": {"type": "string", "description": "e.g. 'Solar PV installation'"},
        "services_needed": {
            "type": "array", "items": {"type": "string"},
            "description": "What a local partner would need to provide (install, civil works, logistics, ...)",
        },
        "search_queries": {
            "type": "array", "items": {"type": "string"},
            "description": "3-5 web search queries to find such local companies",
        },
        "summary": {"type": "string", "description": "One sentence: what kind of partner, where"},
    },
    "required": ["delivery_country", "delivery_locations", "sector", "services_needed", "search_queries", "summary"],
    "additionalProperties": False,
}

FOUND_COMPANIES_SCHEMA = {
    "type": "object",
    "properties": {
        "companies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "company": {"type": "string"},
                    "country": {"type": "string"},
                    "city": {"type": "string", "description": "'' if unknown"},
                    "services": {"type": "string", "description": "What they do, short"},
                    "website": {"type": "string", "description": "'' if unknown"},
                    "contact_name": {"type": "string", "description": "'' if unknown"},
                    "contact_email": {"type": "string", "description": "'' if not seen in the notes"},
                    "contact_phone": {"type": "string", "description": "'' if not seen in the notes"},
                    "source_url": {"type": "string", "description": "Page where the company was found"},
                    "score": {"type": "integer", "description": "0-100 fit for this tender"},
                    "reason": {"type": "string", "description": "One short sentence citing the facts"},
                },
                "required": ["company", "country", "city", "services", "website", "contact_name",
                             "contact_email", "contact_phone", "source_url", "score", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["companies"],
    "additionalProperties": False,
}

EMAIL_SCHEMA = {
    "type": "object",
    "properties": {"subject": {"type": "string"}, "body": {"type": "string"}},
    "required": ["subject", "body"],
    "additionalProperties": False,
}

PARTNER_NEED_SCHEMA = {
    "type": "object",
    "properties": {
        "needed": {"type": "boolean", "description": "True if a local/JV partner is likely needed"},
        "reason": {"type": "string", "description": "One short sentence citing the facts"},
    },
    "required": ["needed", "reason"],
    "additionalProperties": False,
}

OPTIN_CARD_SCHEMA = {
    "type": "object",
    "properties": {
        "portal_url": {
            "type": "string",
            "description": "The supplier/bidder portal link to opt in or submit on, copied "
            "verbatim from one of the given links, or '' if none look right",
        },
        "registration_note": {
            "type": "string",
            "description": "One short sentence on any registration requirement named in the "
            "tender text (e.g. a specific portal or registration level), or '' if none",
        },
    },
    "required": ["portal_url", "registration_note"],
    "additionalProperties": False,
}


async def _ask_claude(system: str, content: str, schema: dict) -> dict:
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        raise HTTPException(503, "AI is not set up: add ANTHROPIC_API_KEY to tea_backend/.env and restart the backend")
    try:
        async with anthropic.AsyncAnthropic() as client, client.beta.messages.stream(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=system,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": content}],
        ) as stream:
            response = await stream.get_final_message()
    except anthropic.AuthenticationError:
        raise HTTPException(503, "ANTHROPIC_API_KEY is invalid on the server")
    except anthropic.RateLimitError:
        raise HTTPException(429, "AI rate limit reached, try again in a minute")
    except anthropic.APIStatusError as exc:
        raise HTTPException(502, f"AI service error {exc.status_code}")
    except anthropic.APIConnectionError:
        raise HTTPException(502, "Could not reach the AI service")
    if response.stop_reason == "refusal":
        raise HTTPException(502, "The AI declined this request")
    text = next((b.text for b in response.content if b.type == "text"), "")
    return json.loads(text)


MAX_PAUSE_RESUMES = 4


async def _web_research(system: str, content: str, max_searches: int = 10) -> tuple[str, set[str]]:
    """Claude with the server-side web search tool. Returns (research notes, every URL that
    actually came back from a search or citation) so callers can reject invented sources."""
    if not os.getenv("ANTHROPIC_API_KEY", "").strip():
        raise HTTPException(503, "AI is not set up: add ANTHROPIC_API_KEY to tea_backend/.env and restart the backend")
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches}]
    messages: list = [{"role": "user", "content": content}]
    notes: list[str] = []
    urls: set[str] = set()
    try:
        async with anthropic.AsyncAnthropic() as client:
            for _ in range(MAX_PAUSE_RESUMES + 1):
                async with client.beta.messages.stream(
                    model=MODEL,
                    max_tokens=32000,
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                    system=system,
                    tools=tools,
                    output_config={"effort": "medium"},
                    messages=messages,
                ) as stream:
                    response = await stream.get_final_message()
                for block in response.content:
                    if block.type == "text":
                        notes.append(block.text)
                        urls.update(c.url for c in (block.citations or []) if getattr(c, "url", None))
                    elif block.type == "web_search_tool_result" and isinstance(block.content, list):
                        urls.update(r.url for r in block.content if getattr(r, "url", None))
                if response.stop_reason != "pause_turn":
                    break
                # Server-side search loop hit its iteration cap; re-send so it resumes.
                messages.append({"role": "assistant", "content": response.content})
    except anthropic.AuthenticationError:
        raise HTTPException(503, "ANTHROPIC_API_KEY is invalid on the server")
    except anthropic.RateLimitError:
        raise HTTPException(429, "AI rate limit reached, try again in a minute")
    except anthropic.APIStatusError as exc:
        raise HTTPException(502, f"AI service error {exc.status_code}")
    except anthropic.APIConnectionError:
        raise HTTPException(502, "Could not reach the AI service")
    if response.stop_reason == "refusal":
        raise HTTPException(502, "The AI declined this request")
    return "".join(notes).strip(), urls


def _domain(url: str) -> str:
    host = urlparse(url if "//" in url else f"//{url}").hostname or ""
    return host.lower().removeprefix("www.")


def _partner_text(p: dict) -> str:
    fields = ["company", "country", "services", "past_work", "documents", "notes"]
    return "\n".join(f"{f}: {p[f]}" for f in fields if p.get(f))


def _tender_text(t: dict) -> str:
    return t.get("ai_context") or f"Title: {t.get('title')}\nAgency: {t.get('agency')}\nCountries: {t.get('countries')}\n\n{t.get('description') or ''}"


async def auto_create_optin_card(bid_request_id: int) -> None:
    """S05 step 1: right after the CEO approves the bid (G1), the AI creates the opt-in card –
    best-guess portal link (from the UNGM notice's own links) and any registration requirement it
    can find in the tender text – and sends it straight to the CEO for approval. Best effort: if
    the AI isn't configured or the tender hasn't been fetched yet, still queues a blank card for
    the CEO rather than blocking the opt-in step on AI availability. Never raises."""
    conn = db()
    row = conn.execute(
        "SELECT * FROM approved_tenders WHERE bid_request_id = ?", (bid_request_id,)
    ).fetchone()
    if not row:
        conn.close()
        return
    tender = dict(row)
    approved_id = tender["id"]
    conn.execute("INSERT OR IGNORE INTO tender_stage (approved_tender_id) VALUES (?)", (approved_id,))
    stage = conn.execute(
        "SELECT * FROM tender_stage WHERE approved_tender_id = ?", (approved_id,)
    ).fetchone()
    if stage["optin_status"] != "not_started":
        conn.close()  # already created or already acted on – don't overwrite
        return
    conn.commit()
    conn.close()

    portal_url, registration_note = None, None
    try:
        links = json.loads(tender.get("links") or "[]")
        links_xml = "\n".join(
            f'<link url="{l.get("url", "")}">{l.get("description", "")}</link>' for l in links
        ) or "(no links on this notice)"
        data = await _ask_claude(
            "From a UN tender notice, find the supplier/bidder portal link to click 'Opt In' or "
            "submit a bid on - not a generic info or contacts link. Also note any explicit "
            "registration requirement in the tender text (e.g. a named portal, or a registration "
            "level/category). Never invent a link that isn't given.",
            f"<tender>\n{_tender_text(tender)}\n</tender>\n\n<links>\n{links_xml}\n</links>",
            OPTIN_CARD_SCHEMA,
        )
        portal_url = (data.get("portal_url") or "").strip() or None
        registration_note = (data.get("registration_note") or "").strip() or None
    except HTTPException:
        pass  # AI not configured/unavailable - the CEO still gets a card, just without the AI fill

    conn = db()
    conn.execute("""
        UPDATE tender_stage SET portal_url = ?, optin_registration_note = ?,
            optin_status = 'pending_ceo', optin_requested_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
        WHERE approved_tender_id = ? AND optin_status = 'not_started'
    """, (portal_url, registration_note, approved_id))
    conn.commit()
    conn.close()


@router.post("/{approved_id}/partner-recommendation")
async def ai_partner_recommendation(approved_id: int, current_user: dict = Depends(get_current_user)):
    """AI suggests whether this tender likely needs a local/JV partner, with a reason. Kowsalya
    still decides – this only pre-fills the suggestion, it never sets partner_mode itself."""
    conn = db()
    tender = _tender(conn, approved_id, current_user)
    conn.commit()
    conn.close()

    data = await _ask_claude(
        "You help GREEN DigitALL, a solar and renewable-energy company, decide whether it needs a "
        "local or JV partner to bid a UN tender. Say needed=true if the tender requires local "
        "registration/presence, local content, skills or licences GREEN DigitALL may not have, or "
        "needed=false if GREEN DigitALL can reasonably deliver and register alone. reason is one "
        "short sentence citing the facts from the tender. Never invent facts not in the tender.",
        f"<tender>\n{_tender_text(tender)}\n</tender>",
        PARTNER_NEED_SCHEMA,
    )
    conn = db()
    conn.execute(
        "UPDATE tender_stage SET partner_ai_suggestion = ?, partner_ai_reason = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE approved_tender_id = ?",
        ("needed" if data.get("needed") else "not_needed", data.get("reason"), approved_id),
    )
    conn.commit()
    out = _state(conn, approved_id, current_user)
    conn.close()
    return out


_running_jobs: set[asyncio.Task] = set()  # keep references so tasks aren't garbage-collected


@router.post("/{approved_id}/shortlist", status_code=202)
async def ai_shortlist(approved_id: int, current_user: dict = Depends(get_current_user)):
    """Starts the partner web search in the background (it takes 1-3 minutes, longer than a proxy
    like nginx waits) and returns at once with stage.partner_search_status = 'running'.
    Poll GET /{approved_id} until the status is 'done' or 'failed'."""
    conn = db()
    try:
        _tender(conn, approved_id, current_user)
        conn.commit()
        started = conn.execute(
            "UPDATE tender_stage SET partner_search_status = 'running', partner_search_error = NULL, "
            "partner_search_started_at = CURRENT_TIMESTAMP "
            "WHERE approved_tender_id = ? AND COALESCE(partner_search_status, '') <> 'running'",
            (approved_id,),
        ).rowcount
        conn.commit()
        if started:
            task = asyncio.create_task(_partner_search_job(approved_id, dict(current_user)))
            _running_jobs.add(task)
            task.add_done_callback(_running_jobs.discard)
        return _state(conn, approved_id, current_user)
    finally:
        conn.close()


async def _partner_search_job(approved_id: int, user: dict) -> None:
    """Background wrapper: records 'done' or 'failed' (with a readable error). Never raises."""
    status, error = "done", None
    try:
        await _partner_search(approved_id, user)
    except HTTPException as exc:
        status, error = "failed", str(exc.detail)
    except Exception as exc:  # noqa: BLE001 - store anything else so the UI can show it
        status, error = "failed", f"Partner search failed: {exc}"[:400]
    conn = db()
    conn.execute(
        "UPDATE tender_stage SET partner_search_status = ?, partner_search_error = ? WHERE approved_tender_id = ?",
        (status, error, approved_id),
    )
    conn.commit()
    conn.close()


async def _partner_search(approved_id: int, current_user: dict) -> None:
    """Finds local partner companies on the web for this tender:
    1) AI reads the tender -> delivery location, sector, services, search queries;
    2) AI searches the web for real companies and their contact details;
    3) AI structures the findings; companies whose source page didn't come back from the search
       are dropped. Results go into the partner register and onto this tender with a fit score."""
    conn = db()
    tender = _tender(conn, approved_id, current_user)
    conn.commit()
    conn.close()

    profile = await _ask_claude(
        "You help GREEN DigitALL, a solar and renewable-energy company, find a local partner or JV "
        "partner for a UN tender. From the tender, extract where the work is delivered, the sector, "
        "what a local partner would need to provide, and 3-5 web search queries (in English, and in the "
        "local language if useful) that would find real companies offering that in that location. Use "
        "only facts from the tender.",
        f"<tender>\n{_tender_text(tender)}\n</tender>",
        SEARCH_PROFILE_SCHEMA,
    )

    notes, found_urls = await _web_research(
        "You research local companies for a bid team. Use web search to find real, currently operating "
        "companies that could partner on the tender described. Prefer companies based in the delivery "
        "locations, then elsewhere in the delivery country. For each company write: name, city, country, "
        "services, website, contact person, email, phone, and the URL of the page where you found it. "
        "Only report contact details you actually saw on a page; write 'not found' otherwise - never "
        "guess an email address. Report up to 8 companies, best fit first.",
        f"<search_profile>\n{json.dumps(profile, ensure_ascii=False, indent=2)}\n</search_profile>",
    )
    if not notes:
        raise HTTPException(502, "The web search returned nothing for this tender, try again")

    data = await _ask_claude(
        "Turn research notes about local companies into structured records for a UN tender bid. Copy "
        "names, contact details and URLs exactly as written in the notes; use '' for anything the notes "
        "don't give or mark 'not found'. Never invent companies or contact details. score is 0-100 fit for "
        "this tender (location match matters most, then relevant services); reason is one short sentence "
        "citing the facts, e.g. 'Herat-based solar installer; listed 2 UNDP rooftop projects'.",
        f"<search_profile>\n{json.dumps(profile, ensure_ascii=False)}\n</search_profile>\n\n"
        f"<notes>\n{notes}\n</notes>",
        FOUND_COMPANIES_SCHEMA,
    )

    found_domains = {_domain(u) for u in found_urls}
    clean = lambda v: (v or "").strip() or None  # noqa: E731
    conn = db()
    # A new search replaces this tender's previous web results, except companies already emailed.
    conn.execute("""
        DELETE FROM partners WHERE origin = 'web' AND found_for_tender_id = ?
        AND NOT EXISTS (SELECT 1 FROM tender_emails e WHERE e.approved_tender_id = ?
                        AND e.contact_kind = 'partner' AND e.contact_id = partners.id)
    """, (approved_id, approved_id))
    added = 0
    for c in data.get("companies", [])[:8]:
        name, source = clean(c.get("company")), clean(c.get("source_url"))
        if not name or not source or (source not in found_urls and _domain(source) not in found_domains):
            continue
        website = clean(c.get("website"))
        fields = {
            "country": clean(", ".join(x for x in (c.get("city"), c.get("country")) if x and x.strip())),
            "services": clean(c.get("services")),
            "contact_name": clean(c.get("contact_name")),
            "contact_email": clean(c.get("contact_email")),
            "contact_phone": clean(c.get("contact_phone")),
            "website": website,
            "source_url": source,
        }
        # Match a manual register partner, or a web result of THIS tender; never another tender's.
        existing = conn.execute(
            "SELECT id, origin FROM partners WHERE (lower(company) = lower(?) "
            "OR (? IS NOT NULL AND lower(website) = lower(?))) "
            "AND (origin = 'manual' OR found_for_tender_id = ?) ORDER BY origin = 'manual' DESC LIMIT 1",
            (name, website, website, approved_id),
        ).fetchone()
        if existing and existing["origin"] == "manual":
            pid = existing["id"]  # already in the register: link it, never edit a manual entry
        elif existing:
            pid = existing["id"]
            conn.execute(
                "UPDATE partners SET " + ", ".join(f"{k} = COALESCE(NULLIF({k}, ''), ?)" for k in fields)
                + ", updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [*fields.values(), pid],
            )
        else:
            pid = conn.execute(
                f"INSERT INTO partners (company, {', '.join(fields)}, notes, origin, found_for_tender_id, "
                f"created_by_user_id) VALUES (?, {', '.join('?' for _ in fields)}, ?, 'web', ?, ?)",
                [name, *fields.values(), "Found by AI web search", approved_id, current_user["id"]],
            ).lastrowid
        score = max(0, min(100, int(c.get("score") or 0)))
        conn.execute("""
            INSERT INTO tender_partners (approved_tender_id, partner_id, ai_score, ai_reason)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (approved_tender_id, partner_id)
            DO UPDATE SET ai_score = excluded.ai_score, ai_reason = excluded.ai_reason
        """, (approved_id, pid, score, clean(c.get("reason"))))
        added += 1
    conn.execute(
        "UPDATE tender_stage SET partner_search_summary = ?, partner_mode = CASE WHEN partner_mode = "
        "'undecided' THEN 'needed' ELSE partner_mode END WHERE approved_tender_id = ?",
        (f"{profile.get('summary') or ''} – {added} compan{'y' if added == 1 else 'ies'} found online.".strip(" –"),
         approved_id),
    )
    conn.commit()
    conn.close()


@router.post("/tender-partners/{tp_id}/draft-email")
async def ai_draft_email(tp_id: int, current_user: dict = Depends(get_current_user)):
    """AI drafts a short project summary + first intro email. It is NOT sent; the CEO must approve."""
    conn = db()
    tp, tender = _tender_partner(conn, tp_id, current_user)
    if tp["email_status"] in ("approved", "sent"):
        conn.close()
        raise HTTPException(409, "The email is already approved; it can't be redrafted")
    partner = _get_partner(conn, tp["partner_id"])
    conn.close()

    data = await _ask_claude(
        "Write a first introduction email from GREEN DigitALL (a solar and renewable-energy company) to a "
        "potential local/JV partner about a UN tender. Start the body with a 2-3 sentence project summary "
        "(agency, what is being procured, location, submission deadline if known), then explain why we'd "
        "like to partner with them, and ask whether they are interested and available, and which company "
        "documents they can share. Polite, concise, under 200 words, plain text, sign off as "
        "'GREEN DigitALL Bid Team'. Use only facts from the inputs.",
        f"<tender>\n{_tender_text(tender)}\n</tender>\n\n<partner>\n{_partner_text(partner)}\n"
        f"contact_name: {partner.get('contact_name') or ''}\n</partner>",
        EMAIL_SCHEMA,
    )
    conn = db()
    conn.execute(
        "UPDATE tender_partners SET email_subject = ?, email_body = ?, email_status = 'draft' WHERE id = ?",
        (data.get("subject"), data.get("body"), tp_id),
    )
    conn.commit()
    out = _state(conn, tp["approved_tender_id"], current_user)
    conn.close()
    return out


class TenderPartnerUpdate(BaseModel):
    email_subject: Optional[str] = None
    email_body: Optional[str] = None
    checklist: Optional[list] = None


@router.patch("/tender-partners/{tp_id}")
async def update_tender_partner(tp_id: int, body: TenderPartnerUpdate, current_user: dict = Depends(get_current_user)):
    conn = db()
    tp, _ = _tender_partner(conn, tp_id, current_user)
    sets = body.model_dump(exclude_unset=True)
    if ("email_subject" in sets or "email_body" in sets):
        if tp["email_status"] in ("approved", "sent"):
            conn.close()
            raise HTTPException(409, "The email is already approved by the CEO and can't be changed")
        if tp["email_status"] == "none":
            sets["email_status"] = "draft"
        elif tp["email_status"] == "pending_ceo":
            sets["email_status"] = "draft"  # edited after asking: needs a fresh request
    if "checklist" in sets:
        sets["checklist"] = json.dumps(sets["checklist"], ensure_ascii=False)
    if sets:
        conn.execute(
            f"UPDATE tender_partners SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
            [*sets.values(), tp_id],
        )
        conn.commit()
    out = _state(conn, tp["approved_tender_id"], current_user)
    conn.close()
    return out


@router.post("/tender-partners/{tp_id}/email/{action}")
async def email_action(
    tp_id: int,
    action: Literal["request_approval", "approve", "mark_sent"],
    current_user: dict = Depends(get_current_user),
):
    """Intro email gate: draft -> pending_ceo -> approved (CEO only) -> sent (sent by hand, then marked)."""
    conn = db()
    tp, tender = _tender_partner(conn, tp_id, current_user)

    def fail(code, msg):
        conn.close()
        raise HTTPException(code, msg)

    status = tp["email_status"]
    if action == "request_approval":
        if status != "draft" or not (tp["email_body"] or "").strip():
            fail(409, "Draft the email first")
        conn.execute("UPDATE tender_partners SET email_status = 'pending_ceo' WHERE id = ?", (tp_id,))
    elif action == "approve":
        _require_ceo(tender, current_user)
        if status != "pending_ceo":
            fail(409, "Nothing to approve")
        conn.execute("""UPDATE tender_partners SET email_status = 'approved', email_approved_by_user_id = ?,
                        email_approved_at = CURRENT_TIMESTAMP WHERE id = ?""", (current_user["id"], tp_id))
    elif action == "mark_sent":
        if status != "approved":
            fail(409, "The CEO has to approve the email before it is sent")
        conn.execute("UPDATE tender_partners SET email_status = 'sent', email_sent_at = CURRENT_TIMESTAMP WHERE id = ?", (tp_id,))
    conn.commit()
    out = _state(conn, tp["approved_tender_id"], current_user)
    conn.close()
    return out


@router.post("/tender-partners/{tp_id}/confirm")
async def confirm_partner(
    tp_id: int,
    confirmation_note: str = Form(..., min_length=3, max_length=1000),
    file: Optional[UploadFile] = File(None),
    current_user: dict = Depends(get_current_user),
):
    """Partner confirmed IN WRITING. confirmation_note says where (e.g. 'Email from J. Moyo, 3 Dec'),
    and the written confirmation itself can be attached as a file."""
    conn = db()
    tp, _ = _tender_partner(conn, tp_id, current_user)
    file_path = _save_upload(file, CONFIRMATION_DIR, "/uploads/partner_confirmations") if file and file.filename else None
    conn.execute("""UPDATE tender_partners SET confirmed = 1, confirmation_note = ?,
                    confirmation_file_path = COALESCE(?, confirmation_file_path),
                    confirmed_by_user_id = ?, confirmed_at = CURRENT_TIMESTAMP WHERE id = ?""",
                 (confirmation_note.strip(), file_path, current_user["id"], tp_id))
    conn.execute("UPDATE tender_stage SET partner_mode = 'needed' WHERE approved_tender_id = ?",
                 (tp["approved_tender_id"],))
    conn.commit()
    out = _state(conn, tp["approved_tender_id"], current_user)
    conn.close()
    return out


@router.delete("/tender-partners/{tp_id}")
async def remove_tender_partner(tp_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    tp, _ = _tender_partner(conn, tp_id, current_user)
    conn.execute("DELETE FROM tender_partners WHERE id = ?", (tp_id,))
    # A web-found company belongs to the tenders it was found for; drop it once none use it.
    conn.execute(
        "DELETE FROM partners WHERE id = ? AND origin = 'web' "
        "AND NOT EXISTS (SELECT 1 FROM tender_partners WHERE partner_id = ?)",
        (tp["partner_id"], tp["partner_id"]),
    )
    conn.commit()
    out = _state(conn, tp["approved_tender_id"], current_user)
    conn.close()
    return out


init_tables()
