"""Step 5 of turning tender documents into a proposal: the draft.

One background job does two things at the same time:
  - writes every section of the Step 4 outline (the buyer's own headings) from the GREEN library
    (templates/standard_annexes.html: project references, CVs, organisation, financials), with a
    source for every claim and a list of what the team still has to provide;
  - fills the agency's own Word / Excel / PDF forms in place (api/form_filler.py), keeping their
    layout. Price fields, signatures and stamps are always left blank.

Requires "Analyse documents" to have run (it needs the Step 3 requirements and Step 4 outline).
"""
import asyncio
import html
import json
import os
import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from api import form_filler
from api import tender_documents as td
from api.ai_tenders import standard_annexes
from api.auth import get_current_user

router = APIRouter()

_obj, _arr, _STR = td._obj, td._arr, td._STR
FILLED_DIR = "filled"  # tender_docs/<ai_tender_id>/filled/<document id><ext>
FORM_DOC_TYPES = ("form", "price_schedule")


def init_table() -> None:
    conn = td.db()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_tenders)")}
    for column, ddl in (
        ("proposal_draft", "TEXT"),          # JSON: drafted sections + filled forms report
        ("proposal_draft_status", "TEXT"),   # NULL | running | done | failed
        ("proposal_draft_error", "TEXT"),
        ("proposal_drafted_at", "TIMESTAMP"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE ai_tenders ADD COLUMN {column} {ddl}")
    conn.execute(
        "UPDATE ai_tenders SET proposal_draft_status = 'failed', "
        "proposal_draft_error = 'Interrupted by a backend restart, run it again' "
        "WHERE proposal_draft_status = 'running'"
    )
    conn.commit()
    conn.close()


def library_text() -> str:
    """The GREEN library as plain text, keeping its headings so the AI can cite them."""
    raw = standard_annexes()
    raw = re.sub(r"<h([1-4])[^>]*>(.*?)</h\1>", lambda m: "\n" + "#" * int(m.group(1)) + " " + m.group(2) + "\n",
                 raw, flags=re.S)
    raw = re.sub(r"</(p|tr|li|div)>|<br\s*/?>", "\n", raw)
    raw = re.sub(r"</t[dh]>", " | ", raw)
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _library_block() -> dict:
    return {"type": "document", "title": "GREEN library (company profile, projects, CVs, financials)",
            "source": {"type": "text", "media_type": "text/plain", "data": library_text()},
            "cache_control": {"type": "ephemeral"}}


def _tender_facts(row) -> str:
    facts = {k: row[k] for k in ("title", "reference", "agency", "countries", "deadline", "tender_notice_id") if row[k]}
    return "Tender (from the UNGM notice): " + json.dumps(facts, ensure_ascii=False)


# ---------------------------------------------------------------- section drafting

DRAFT_SCHEMA = _obj({
    "sections": _arr(_obj({
        "number": _STR,
        "heading": _STR,
        "level": {"type": "integer", "enum": [1, 2]},
        "blocks": _arr(_obj({
            "kind": {"type": "string", "enum": ["paragraph", "bullet"]},
            "text": _STR,
            "sources": _arr(_STR),
        })),
        "to_provide": _arr(_STR),
    })),
})

DRAFT_SYSTEM = (
    "You are a senior bid writer at GREEN Limited, a Papua New Guinea solar and energy company "
    "(call it GREEN Limited, as the library does), writing our proposal for a UN tender. You get the tender documents, the GREEN library "
    "(our company material: project references, CVs of key personnel, organisational structure, "
    "audited financials, joint-venture partner documents) and the proposal outline with the list of "
    "requirements.\n"
    "Write every section of the outline, in the outline's order, with its number and heading exactly "
    "as given (they are the buyer's own headings - do not rename them).\n"
    "Rules:\n"
    "1. Every claim needs a source in 'sources': 'Library: <annex/heading>' for anything about GREEN "
    "(projects, people, equipment, experience, financials), 'Tender: <document>, <clause/page>' for "
    "anything about the buyer, the scope or the requirements. A block with no claim (e.g. a linking "
    "sentence) may have an empty list.\n"
    "2. Facts about GREEN come ONLY from the library. Never invent projects, names, numbers, years, "
    "certifications, licences, equipment or revenue. When the library doesn't have what a section "
    "needs, write around it and add a precise item to 'to_provide' (e.g. 'Pakistan Engineering Council "
    "C-5 licence - not in library'). Material from the joint-venture partner (Matanisiga Traders) is "
    "theirs, not GREEN's: only use it as the JV partner's and say so.\n"
    "3. Never write any price, rate, cost, discount or total of our offer: write 'See the Financial "
    "Proposal.' instead. Past contract values from the library are allowed as experience.\n"
    "4. Answer the buyer's evaluation criteria and the mandatory requirements that belong to each "
    "section; be specific to this tender, not generic. Respect page limits.\n"
    "5. When a section is answered by one of the buyer's forms (a schedule or returnable form that is "
    "filled in separately), keep the narrative short: say the completed form is attached and summarise "
    "the evidence we provide with it.\n"
    "6. Professional, concise English. Plain text only (no markdown); use 'bullet' blocks for lists."
)


def _draft_prompt(row, analysis: dict, outline: dict) -> str:
    sections = [{k: s.get(k) for k in ("number", "heading", "level", "what_to_include", "page_limit")}
                for s in outline.get("sections", [])]
    reqs = [{"id": f"R{i + 1}", "requirement": r.get("requirement"), "obligation": r.get("obligation"),
             "part": r.get("proposal_part"), "answered_by": r.get("answered_by")}
            for i, r in enumerate(analysis.get("requirements") or [])]
    return (
        _tender_facts(row)
        + "\n\nProposal outline (write these sections):\n" + json.dumps(sections, ensure_ascii=False)
        + "\n\nRequirements (compliance matrix):\n" + json.dumps(reqs, ensure_ascii=False)
        + "\n\nWrite the proposal draft."
    )


# ---------------------------------------------------------------- form filling

FILL_SCHEMA = _obj({
    "fills": _arr(_obj({
        "id": _STR,
        "status": {"type": "string", "enum": ["filled", "needs_input", "not_a_field"]},
        "value": _STR,
        "source": _STR,
    })),
})

FILL_SYSTEM = (
    "You fill in a UN agency's returnable form for our bid. The bidder is GREEN Limited (the name and "
    "company facts are in the GREEN library). You get the list of blanks found in the form: for each, "
    "its heading (which schedule/form it is in), the label next to it, the column header (for table "
    "cells), the placeholder text and the line around it. Return one entry per blank id.\n"
    "- status filled: value is exactly what goes in the blank (just the value - e.g. for "
    "'[insert name of bidder]' only the company name; no label, no brackets). source says where it "
    "comes from: 'Library: <heading>' or 'Tender: <field>'.\n"
    "- status needs_input: we must fill it ourselves. value '' and source says what is needed, e.g. "
    "'Trade licence number - not in library'. Use this for anything the library or the tender facts "
    "don't give - never invent names, numbers, dates, addresses or licence numbers. Also for the date "
    "of signing, signatures, stamps, and every price, rate, amount or total of our offer.\n"
    "- status not_a_field: not a blank for us (the buyer's own text in brackets such as '[two (2)]', "
    "instructions, notes, layout cells, or spare table rows we have nothing for). value ''.\n"
    "Tables: fill rows in order with real entries from the library (e.g. key personnel from the CVs, "
    "past projects from the project references with client, value, dates and role as stated there); "
    "rows beyond what the library supports are not_a_field. Joint-venture forms: needs_input (whether "
    "we bid as a JV is the team's decision). Keep values short enough for the blank."
)


async def _fill_form(row, doc, content: list, analysis_rules: dict, sem: asyncio.Semaphore) -> dict:
    """Fill one form file, using the full tender documents (not just the compact rules summary) so
    the AI can look up the exact clause/page a blank needs. Returns its report; writes the filled
    copy under tender_docs/<id>/filled/."""
    ext = os.path.splitext(doc["name"])[1].lower()
    report = {"document_id": doc["id"], "name": doc["name"], "status": "failed", "message": "",
              "filled": 0, "needs_input": [], "price_blank": 0, "signature_blank": 0}
    src = os.path.join(td.DOCS_DIR, str(row["id"]), doc["stored_name"])
    try:
        with open(src, "rb") as f:
            data = f.read()
        slots = form_filler.find_slots(data, ext)
    except form_filler.FormError as exc:
        return {**report, "status": "unsupported", "message": str(exc)}
    except Exception as exc:  # noqa: BLE001 - damaged file etc.
        return {**report, "message": f"Could not read the form: {exc}"[:300]}
    if not slots:
        return {**report, "status": "unsupported", "message": "No blanks to fill were found in this file."}

    by_id = {s["id"]: s for s in slots}
    ask = [line for s in slots if (line := form_filler.slot_prompt_line(s))]
    fills = []
    if ask:
        fill_content = content + [
            _library_block(),
            {"type": "text", "text": _tender_facts(row) + "\nRules of the tender: "
             + json.dumps(analysis_rules, ensure_ascii=False)[:6000]
             + f"\n\nForm file: {doc['name']}\nBlanks:\n" + json.dumps(ask, ensure_ascii=False)
             + "\n\nFill in this form. Use the tender documents above (not just the rules summary) "
             "for anything that needs the buyer's exact wording, clause or figure."},
        ]
        async with sem:
            try:
                fills = (await td._claude_json(FILL_SYSTEM, fill_content, FILL_SCHEMA, effort="medium",
                                               max_tokens=64000))["fills"]
            except HTTPException as exc:
                return {**report, "message": str(exc.detail)}

    values = {}
    for f in fills:
        s = by_id.get(f.get("id"))
        if not s or s["price"] or s["signature"]:   # code, not the AI, keeps these blank
            continue
        value = (f.get("value") or "").strip()
        if f.get("status") == "filled" and value:
            values[s["id"]] = value
        elif f.get("status") != "not_a_field":
            report["needs_input"].append({"where": s["heading"], "field": s["label"] or s["column_header"]
                                          or s["placeholder"], "what": f.get("source") or ""})
    report["filled"] = len(values)
    report["price_blank"] = sum(1 for s in slots if s["price"])
    report["signature_blank"] = sum(1 for s in slots if s["signature"])
    try:
        out = form_filler.apply_fills(data, ext, values)
    except Exception as exc:  # noqa: BLE001
        return {**report, "message": f"Could not write the form: {exc}"[:300]}
    folder = os.path.join(td.DOCS_DIR, str(row["id"]), FILLED_DIR)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"{doc['id']}{ext}"), "wb") as f:
        f.write(out)
    return {**report, "status": "filled", "file_name": f"FILLED - {doc['name']}"}


def _form_documents(conn, ai_tender_id: int, analysis: dict) -> list:
    """Files to fill: classified as form / price schedule in Step 1, or named in the Tender Brief's forms list."""
    named = {td._norm_name(f.get("document", "")) for f in analysis.get("forms", [])}
    rows = conn.execute(
        "SELECT id, name, stored_name, doc_type FROM ai_tender_documents "
        "WHERE ai_tender_id = ? AND included = 1 ORDER BY id",
        (ai_tender_id,),
    ).fetchall()
    return [r for r in rows if r["doc_type"] in FORM_DOC_TYPES or td._norm_name(r["name"]) in named]


# ---------------------------------------------------------------- job + endpoints

async def _draft_job(ai_tender_id: int) -> None:
    """Background job: drafts the sections and fills the forms. Never raises."""
    try:
        conn = td.db()
        try:
            row = conn.execute("SELECT * FROM ai_tenders WHERE id = ?", (ai_tender_id,)).fetchone()
            analysis = json.loads(row["documents_analysis"] or "{}")
            outline = json.loads(row["proposal_outline"] or "{}")
            content, _ids, _skipped = td._ai_content(conn, ai_tender_id)
            forms = _form_documents(conn, ai_tender_id, analysis)
        finally:
            conn.close()
        sem = asyncio.Semaphore(3)
        draft_task = td._claude_json(
            DRAFT_SYSTEM,
            content + [_library_block(), {"type": "text", "text": _draft_prompt(row, analysis, outline)}],
            DRAFT_SCHEMA, effort="high", max_tokens=64000,
        )
        results = await asyncio.gather(
            draft_task, *[_fill_form(row, d, content, analysis.get("tender_rules") or {}, sem) for d in forms],
        )
        draft = {"sections": results[0]["sections"], "forms": list(results[1:])}
        conn = td.db()
        conn.execute(
            "UPDATE ai_tenders SET proposal_draft = ?, proposal_draft_status = 'done', "
            "proposal_draft_error = NULL, proposal_drafted_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(draft, ensure_ascii=False), ai_tender_id),
        )
        conn.commit()
        conn.close()
    except Exception as exc:  # noqa: BLE001 - store it so the UI can show it
        error = str(exc.detail) if isinstance(exc, HTTPException) else f"Drafting failed: {exc}"
        conn = td.db()
        conn.execute("UPDATE ai_tenders SET proposal_draft_status = 'failed', proposal_draft_error = ? WHERE id = ?",
                     (error[:400], ai_tender_id))
        conn.commit()
        conn.close()


def _out(row) -> dict:
    return {
        "draft": json.loads(row["proposal_draft"]) if row["proposal_draft"] else None,
        "drafted_at": row["proposal_drafted_at"],
        "status": row["proposal_draft_status"],
        "error": row["proposal_draft_error"],
    }


@router.get("/{ai_tender_id}/proposal-draft")
async def get_proposal_draft(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """The last Step 5 draft (draft is null if never run). Poll while status is 'running'."""
    conn = td.db()
    try:
        return _out(td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


@router.post("/{ai_tender_id}/proposal-draft", status_code=202)
async def start_proposal_draft(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """Starts drafting the sections and filling the forms in the background (several minutes)."""
    conn = td.db()
    try:
        row = td._owned(conn, ai_tender_id, current_user)
        outline = json.loads(row["proposal_outline"] or "{}")
        if not outline.get("sections"):
            raise HTTPException(400, "Run 'Analyse documents' first and wait for the outline to finish: the draft follows it.")
        if not row["outline_approved_at"]:
            raise HTTPException(400, "Approve the proposal outline first.")
        started = conn.execute(
            "UPDATE ai_tenders SET proposal_draft_status = 'running', proposal_draft_error = NULL "
            "WHERE id = ? AND COALESCE(proposal_draft_status, '') <> 'running'",
            (ai_tender_id,),
        ).rowcount
        conn.commit()
        if started:
            task = asyncio.create_task(_draft_job(ai_tender_id))
            td._running_jobs.add(task)
            task.add_done_callback(td._running_jobs.discard)
        return _out(td._owned(conn, ai_tender_id, current_user))
    finally:
        conn.close()


@router.get("/{ai_tender_id}/proposal-draft/forms/{doc_id}/file")
async def download_filled_form(ai_tender_id: int, doc_id: int, current_user: dict = Depends(get_current_user)):
    """The agency's form with our answers written in (original layout)."""
    conn = td.db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        doc = td._doc(conn, ai_tender_id, doc_id)
    finally:
        conn.close()
    ext = os.path.splitext(doc["name"])[1].lower()
    path = os.path.join(td.DOCS_DIR, str(ai_tender_id), FILLED_DIR, f"{doc_id}{ext}")
    if not os.path.isfile(path):
        raise HTTPException(404, "This form hasn't been filled yet")
    return FileResponse(path, filename=f"FILLED - {doc['name']}", media_type=doc["content_type"] or "application/octet-stream")


init_table()
