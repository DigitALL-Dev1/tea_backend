"""S08 Supplier Quotes: for a tender being bid, Kowsalya uploads the tender's own bill of quantities
/ specs (an Excel) and the Excel price lists suppliers have sent back, right here - nothing is read
from a separate directory. The AI matches each tender item to the best supplier product, a person
confirms or changes each match, then code builds a cost Excel for Finance - quantity x unit price,
freight, taxes and duties, installation, contingency, with every line linked back to its supplier,
price list and date. No margin and no selling price: this is a cost sheet, not a bid price.
"""
import json
import os
import uuid
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from api import tender_documents as td
from api.auth import get_current_user

router = APIRouter()

FILES_DIR = os.path.join(td.BASE_DIR, "s08_files")


def db():
    return td.db()


def init_table():
    conn = db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS s08_quotes (
            ai_tender_id INTEGER PRIMARY KEY REFERENCES ai_tenders (id) ON DELETE CASCADE,
            started_at TIMESTAMP,
            started_by TEXT,
            tp_name TEXT,
            tp_stored_name TEXT,
            tp_items TEXT,
            tp_status TEXT,
            tp_error TEXT,
            matches TEXT,
            matches_status TEXT,
            matches_error TEXT,
            matched_at TIMESTAMP,
            cost_params TEXT,
            cost_built_at TIMESTAMP,
            cost_stored_name TEXT,
            finance_reviewed_at TIMESTAMP,
            finance_reviewed_by TEXT,
            finance_note TEXT
        )
    """)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(s08_quotes)")}
    for column, ddl in (
        ("ceo_status", "TEXT"),            # NULL | 'pending' | 'approved' | 'rejected'
        ("ceo_sent_at", "TIMESTAMP"),
        ("ceo_sent_by", "TEXT"),
        ("ceo_note", "TEXT"),
        ("ceo_decided_at", "TIMESTAMP"),
        ("ceo_decided_by", "TEXT"),
        ("ceo_decision_note", "TEXT"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE s08_quotes ADD COLUMN {column} {ddl}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS s08_price_lists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ai_tender_id INTEGER NOT NULL REFERENCES ai_tenders (id) ON DELETE CASCADE,
            supplier_name TEXT NOT NULL,
            name TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            size INTEGER NOT NULL,
            uploaded_by TEXT,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            products TEXT,
            parse_status TEXT,
            parse_error TEXT
        )
    """)
    conn.commit()
    conn.close()


init_table()


def _get_row(conn, ai_tender_id: int):
    return conn.execute("SELECT * FROM s08_quotes WHERE ai_tender_id = ?", (ai_tender_id,)).fetchone()


def _ceo_user_id(conn, ai_tender_id: int) -> Optional[int]:
    """The CEO who approved the tender this S08 module belongs to - the person its cost sheet
    gets sent to for approval."""
    row = conn.execute(
        "SELECT at.approved_by_user_id FROM ai_tenders ai "
        "JOIN approved_tenders at ON at.id = ai.approved_tender_id WHERE ai.id = ?",
        (ai_tender_id,),
    ).fetchone()
    return row["approved_by_user_id"] if row else None


def _owned_or_ceo(conn, ai_tender_id: int, user: dict):
    """Like td._owned, but also lets through the CEO this tender's cost sheet was sent to."""
    try:
        return td._owned(conn, ai_tender_id, user)
    except HTTPException:
        if _ceo_user_id(conn, ai_tender_id) == user["id"]:
            return conn.execute("SELECT * FROM ai_tenders WHERE id = ?", (ai_tender_id,)).fetchone()
        raise


def _ensure_row(conn, ai_tender_id: int, user: dict) -> None:
    conn.execute(
        "INSERT INTO s08_quotes (ai_tender_id, started_at, started_by) VALUES (?, CURRENT_TIMESTAMP, ?) "
        "ON CONFLICT(ai_tender_id) DO NOTHING",
        (ai_tender_id, user.get("username", "")),
    )


def _price_list_out(row) -> dict:
    return {
        "id": row["id"], "supplier_name": row["supplier_name"], "name": row["name"],
        "size": row["size"], "uploaded_at": row["uploaded_at"],
        "product_count": len(json.loads(row["products"])) if row["products"] else 0,
        "parse_status": row["parse_status"], "parse_error": row["parse_error"],
    }


def _price_list_catalog(conn, ai_tender_id: int) -> list[dict]:
    pl_rows = conn.execute(
        "SELECT * FROM s08_price_lists WHERE ai_tender_id = ? AND products IS NOT NULL", (ai_tender_id,)
    ).fetchall()
    catalog = []
    for pl in pl_rows:
        for p in json.loads(pl["products"] or "[]"):
            catalog.append({
                "id": len(catalog), "price_list_id": pl["id"], "supplier_name": pl["supplier_name"],
                "price_list_name": pl["name"], "price_list_date": pl["uploaded_at"],
                "product_name": p.get("name", ""), "spec": p.get("spec", ""), "unit": p.get("unit", ""),
                "unit_price": p.get("unit_price", 0), "currency": p.get("currency", ""),
            })
    return catalog


def _state_out(row, ai_tender_id: int) -> dict:
    conn = db()
    try:
        price_lists = conn.execute(
            "SELECT * FROM s08_price_lists WHERE ai_tender_id = ? ORDER BY uploaded_at DESC", (ai_tender_id,)
        ).fetchall()
        catalog = _price_list_catalog(conn, ai_tender_id)
    finally:
        conn.close()
    price_lists_out = [_price_list_out(r) for r in price_lists]
    if row is None:
        return {
            "started": False, "started_at": None, "started_by": None,
            "tender_products": {"name": None, "items": [], "status": None, "error": None},
            "price_lists": price_lists_out, "catalog": catalog,
            "matches": [], "matches_status": None, "matches_error": None, "matched_at": None,
            "cost_sheet": {"built_at": None, "params": None, "available": False},
            "ceo_approval": None,
        }
    return {
        "started": row["started_at"] is not None,
        "started_at": row["started_at"],
        "started_by": row["started_by"],
        "tender_products": {
            "name": row["tp_name"],
            "items": json.loads(row["tp_items"]) if row["tp_items"] else [],
            "status": row["tp_status"],
            "error": row["tp_error"],
        },
        "price_lists": price_lists_out,
        "catalog": catalog,
        "matches": json.loads(row["matches"]) if row["matches"] else [],
        "matches_status": row["matches_status"],
        "matches_error": row["matches_error"],
        "matched_at": row["matched_at"],
        "cost_sheet": {
            "built_at": row["cost_built_at"],
            "params": json.loads(row["cost_params"]) if row["cost_params"] else None,
            "available": row["cost_stored_name"] is not None,
        },
        "ceo_approval": {
            "status": row["ceo_status"],
            "sent_at": row["ceo_sent_at"],
            "sent_by": row["ceo_sent_by"],
            "note": row["ceo_note"],
            "decided_at": row["ceo_decided_at"],
            "decided_by": row["ceo_decided_by"],
            "decision_note": row["ceo_decision_note"],
        } if row["ceo_status"] else None,
    }


class SupplierQuotesListItem(BaseModel):
    ai_tender_id: int
    title: Optional[str] = None
    agency: Optional[str] = None
    reference: Optional[str] = None
    deadline: Optional[str] = None
    started_at: str
    price_list_count: int
    matches_status: Optional[str] = None
    cost_sheet_available: bool
    ceo_status: Optional[str] = None


@router.get("/supplier-quotes", response_model=List[SupplierQuotesListItem])
async def list_supplier_quotes(current_user: dict = Depends(get_current_user)):
    """Every tender this user has moved into S08, for the "Supplier Quotes" nav item."""
    conn = db()
    try:
        rows = conn.execute(
            """
            SELECT q.ai_tender_id, q.started_at, q.matches_status, q.cost_stored_name, q.ceo_status,
                   t.title, t.agency, t.reference, t.deadline
            FROM s08_quotes q
            JOIN ai_tenders t ON t.id = q.ai_tender_id
            WHERE q.started_at IS NOT NULL AND t.moved_by_user_id = ?
            ORDER BY q.started_at DESC
            """,
            (current_user["id"],),
        ).fetchall()
        out = []
        for r in rows:
            pl_count = conn.execute(
                "SELECT COUNT(*) FROM s08_price_lists WHERE ai_tender_id = ?", (r["ai_tender_id"],)
            ).fetchone()[0]
            out.append({
                "ai_tender_id": r["ai_tender_id"],
                "title": r["title"], "agency": r["agency"], "reference": r["reference"], "deadline": r["deadline"],
                "started_at": r["started_at"],
                "price_list_count": pl_count,
                "matches_status": r["matches_status"],
                "cost_sheet_available": r["cost_stored_name"] is not None,
                "ceo_status": r["ceo_status"],
            })
        return out
    finally:
        conn.close()


@router.post("/{ai_tender_id}/supplier-quotes/start")
async def start_supplier_quotes(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """"Move to S08 Supplier quotes": opens this module for the tender (idempotent)."""
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        _ensure_row(conn, ai_tender_id, current_user)
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


@router.get("/{ai_tender_id}/supplier-quotes")
async def get_supplier_quotes(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


# ==================== 1. Inputs: tender products (BOQ/specs) + supplier price lists ====================

TENDER_PRODUCT_SCHEMA = td._obj({
    "name": td._STR,
    "quantity": {"type": "number", "description": "0 if no quantity is stated"},
    "unit": {"type": "string", "description": "e.g. 'unit', 'set', 'lot', 'm', or '' if not stated"},
    "specification": td._STR,
})
TENDER_PRODUCTS_SCHEMA = td._obj({"items": td._arr(TENDER_PRODUCT_SCHEMA)})
TENDER_PRODUCTS_SYSTEM = (
    "You read a tender's bill of quantities / technical specification document (an Excel, PDF or Word "
    "file, given to you as plain text) and extract every product or service line the bidder must supply: "
    "its name, quantity, unit, and the key technical specification stated for it. Use only what the "
    "document actually says - never invent a quantity or spec. Skip header/section/total/blank lines; "
    "one entry per real line item. If items are grouped under a lot, still list each distinct product "
    "named within it."
)

BOQ_UPLOAD_EXTS = (".xlsx", ".xlsm", ".xls", ".pdf", ".docx")


@router.post("/{ai_tender_id}/supplier-quotes/tender-products")
async def upload_tender_products(ai_tender_id: int, file: UploadFile = File(...),
                                  current_user: dict = Depends(get_current_user)):
    """Upload the tender's own BOQ/specs Excel and parse it into line items to match against suppliers."""
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
    finally:
        conn.close()

    data = await file.read()
    if len(data) > td.MAX_FILE_BYTES:
        raise HTTPException(400, "File is too large (50 MB max)")
    name = td._safe_name(file.filename or "tender-products")
    ext = os.path.splitext(name)[1].lower()
    if ext not in BOQ_UPLOAD_EXTS:
        raise HTTPException(400, "Only Excel, PDF or Word BOQ/specs files (.xlsx, .xlsm, .xls, .pdf, .docx) are supported")
    folder = os.path.join(FILES_DIR, str(ai_tender_id))
    os.makedirs(folder, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(folder, stored), "wb") as f:
        f.write(data)

    conn = db()
    try:
        _ensure_row(conn, ai_tender_id, current_user)
        conn.execute(
            "UPDATE s08_quotes SET tp_name = ?, tp_stored_name = ?, tp_status = 'running', tp_error = NULL "
            "WHERE ai_tender_id = ?",
            (name, stored, ai_tender_id),
        )
        conn.commit()
    finally:
        conn.close()

    try:
        rows_text = td._extract_text(data, ext)
        if not rows_text or not rows_text.strip():
            raise ValueError("Could not read any text from this file")
        result = await td._claude_json(
            TENDER_PRODUCTS_SYSTEM, [{"type": "text", "text": rows_text}], TENDER_PRODUCTS_SCHEMA,
            effort="medium", step="reading the tender's BOQ/specs",
        )
        items = result.get("items", [])
        for i, it in enumerate(items, start=1):
            it["id"] = i
        error = None
    except HTTPException as exc:
        items, error = None, str(exc.detail)
    except Exception as exc:
        items, error = None, str(exc)[:300]

    conn = db()
    try:
        if items is not None:
            conn.execute(
                "UPDATE s08_quotes SET tp_items = ?, tp_status = 'done', tp_error = NULL WHERE ai_tender_id = ?",
                (json.dumps(items), ai_tender_id),
            )
        else:
            conn.execute(
                "UPDATE s08_quotes SET tp_status = 'failed', tp_error = ? WHERE ai_tender_id = ?",
                (error, ai_tender_id),
            )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


PRODUCT_SCHEMA = td._obj({
    "name": td._STR,
    "spec": {"type": "string", "description": "Key technical specification/model, or '' if none stated"},
    "unit": {"type": "string", "description": "e.g. 'unit', 'kWh', 'm', 'set', 'lot', or '' if not stated"},
    "unit_price": {"type": "number", "description": "0 if no price is given for this row"},
    "currency": {"type": "string", "description": "e.g. 'USD', 'PGK', 'AUD', or '' if not stated"},
    "moq": {"type": "string", "description": "Minimum order quantity if stated, else ''"},
    "notes": td._STR,
})
PRICE_LIST_SCHEMA = td._obj({"products": td._arr(PRODUCT_SCHEMA)})
PRICE_LIST_SYSTEM = (
    "You read a supplier's price list (an Excel, PDF or Word file, given to you as plain text) and "
    "extract every product or service it quotes, each as one entry: its name, key technical spec (model, "
    "capacity, rating...), unit, unit price, currency, minimum order quantity if stated, and any other "
    "notes worth keeping (lead time, validity, warranty...). Use only what the document actually says - "
    "never invent a price or spec. Skip header/total/blank lines; one entry per real product."
)


@router.post("/{ai_tender_id}/supplier-quotes/price-lists")
async def upload_price_list(ai_tender_id: int, supplier_name: str = Form(...), file: UploadFile = File(...),
                             current_user: dict = Depends(get_current_user)):
    """Upload one supplier's price list (Excel), named for that supplier, and parse it into
    structured products. Upload one per supplier you want to match against."""
    supplier_name = supplier_name.strip()
    if not supplier_name:
        raise HTTPException(400, "Supplier name is required")
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
    finally:
        conn.close()

    data = await file.read()
    if len(data) > td.MAX_FILE_BYTES:
        raise HTTPException(400, "File is too large (50 MB max)")
    name = td._safe_name(file.filename or "price-list")
    ext = os.path.splitext(name)[1].lower()
    if ext not in BOQ_UPLOAD_EXTS:
        raise HTTPException(400, "Only Excel, PDF or Word price lists (.xlsx, .xlsm, .xls, .pdf, .docx) are supported")
    folder = os.path.join(FILES_DIR, str(ai_tender_id), "price_lists")
    os.makedirs(folder, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(folder, stored), "wb") as f:
        f.write(data)

    conn = db()
    try:
        _ensure_row(conn, ai_tender_id, current_user)
        cur = conn.execute("""
            INSERT INTO s08_price_lists (ai_tender_id, supplier_name, name, stored_name, size, uploaded_by, parse_status)
            VALUES (?, ?, ?, ?, ?, ?, 'running')
        """, (ai_tender_id, supplier_name, name, stored, len(data), current_user.get("username", "")))
        pl_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    try:
        rows_text = td._extract_text(data, ext)
        if not rows_text or not rows_text.strip():
            raise ValueError("Could not read any text from this file")
        result = await td._claude_json(
            PRICE_LIST_SYSTEM, [{"type": "text", "text": rows_text}], PRICE_LIST_SCHEMA,
            effort="medium", step="reading this price list",
        )
        products, error = result.get("products", []), None
    except HTTPException as exc:
        products, error = None, str(exc.detail)
    except Exception as exc:
        products, error = None, str(exc)[:300]

    conn = db()
    try:
        if products is not None:
            conn.execute(
                "UPDATE s08_price_lists SET products = ?, parse_status = 'done', parse_error = NULL WHERE id = ?",
                (json.dumps(products), pl_id),
            )
        else:
            conn.execute(
                "UPDATE s08_price_lists SET parse_status = 'failed', parse_error = ? WHERE id = ?",
                (error, pl_id),
            )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


@router.delete("/{ai_tender_id}/supplier-quotes/price-lists/{pl_id}")
async def delete_price_list(ai_tender_id: int, pl_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        row = conn.execute(
            "SELECT * FROM s08_price_lists WHERE id = ? AND ai_tender_id = ?", (pl_id, ai_tender_id)
        ).fetchone()
        if row:
            path = os.path.join(FILES_DIR, str(ai_tender_id), "price_lists", row["stored_name"])
            if os.path.isfile(path):
                os.remove(path)
            conn.execute("DELETE FROM s08_price_lists WHERE id = ?", (pl_id,))
            conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


# ==================== 2. The AI matches tender items to supplier products ====================

MATCH_SCHEMA = td._obj({
    "matches": td._arr(td._obj({
        "item_id": {"type": "integer"},
        "found": {"type": "boolean"},
        "price_list_item_id": {"type": "integer", "description": "The chosen product's [PL#n] id; 0 if found is false"},
        "verdict": {"type": "string", "enum": ["exact", "meets_spec", "undersized", "oversized", "wrong_type", "no_match"]},
        "reasoning": td._STR,
    })),
})
MATCH_SYSTEM = (
    "You are a procurement specialist at GREEN DigitALL matching a UN tender's bill of quantities to "
    "the supplier price lists just uploaded for it, to help prepare a cost estimate.\n"
    "For each tender item, look across ALL the given supplier price-list products ([PL#n]) and pick the "
    "single best match, if any exists. Judge by both name and the stated technical specification: a "
    "product that meets or is identical to every stated requirement is 'exact' or 'meets_spec' (same "
    "purpose, equal or better spec). A product that is the right kind of item but fails a stated "
    "requirement is 'undersized', 'oversized' or 'wrong_type' - mark found true so the mismatch stays "
    "visible for review, never silently skip a close-but-wrong candidate. If nothing is even close, set "
    "found to false and verdict to 'no_match'.\n"
    "Only ever choose from the products given to you, by their [PL#n] id - never invent a product, price "
    "or supplier. reasoning is one short sentence on why this is (or isn't) a good match. Return exactly "
    "one entry per [ITEM#n] given to you."
)


@router.post("/{ai_tender_id}/supplier-quotes/match")
async def match_supplier_quotes(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    """The AI matches each tender item to the best product across the price lists uploaded for this tender."""
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        row = _get_row(conn, ai_tender_id)
        if not row or not row["tp_items"]:
            raise HTTPException(400, "Upload the tender's BOQ/specs first")
        tp_items = json.loads(row["tp_items"])
        catalog = _price_list_catalog(conn, ai_tender_id)
    finally:
        conn.close()
    if not catalog:
        raise HTTPException(400, "Upload at least one supplier price list first")
    if not tp_items:
        raise HTTPException(400, "No tender items were read from the BOQ/specs file")

    candidates = dict(enumerate(catalog, start=1))
    lines = [
        f"[PL#{n}] {c['product_name']} | spec: {c['spec']} | unit: {c['unit']} | price: {c['unit_price']} "
        f"{c['currency']} | supplier: {c['supplier_name']}"
        for n, c in candidates.items()
    ]
    items_text = "\n".join(
        f"[ITEM#{it['id']}] {it['name']} | qty: {it.get('quantity', 0)} {it.get('unit', '')} "
        f"| spec: {it.get('specification', '')}"
        for it in tp_items
    )

    result = await td._claude_json(
        MATCH_SYSTEM,
        [{"type": "text", "text": "Tender items:\n" + items_text},
         {"type": "text", "text": "Supplier price-list products:\n" + "\n".join(lines)}],
        MATCH_SCHEMA, effort="medium", step="matching tender items to supplier products",
    )

    by_item = {it["id"]: it for it in tp_items}
    _blank = {"supplier_name": None, "price_list_id": None, "price_list_name": None,
              "price_list_date": None, "product_name": None, "spec": None, "unit": None,
              "unit_price": None, "currency": None}
    matches = []
    for m in result.get("matches", []):
        item = by_item.get(m.get("item_id"))
        if not item:
            continue
        rec = {"item_id": item["id"], "tender_item": item, "verdict": m.get("verdict", "no_match"),
               "reasoning": m.get("reasoning", ""), "status": "ai_suggested"}
        cand = candidates.get(m.get("price_list_item_id")) if m.get("found") else None
        rec.update(cand if cand else _blank)
        matches.append(rec)
    covered = {m["item_id"] for m in matches}
    for it in tp_items:
        if it["id"] not in covered:
            matches.append({"item_id": it["id"], "tender_item": it, "verdict": "no_match", "reasoning": "",
                             "status": "ai_suggested", **_blank})
    matches.sort(key=lambda m: m["item_id"])

    conn = db()
    try:
        conn.execute(
            "UPDATE s08_quotes SET matches = ?, matches_status = 'done', matches_error = NULL, "
            "matched_at = CURRENT_TIMESTAMP WHERE ai_tender_id = ?",
            (json.dumps(matches), ai_tender_id),
        )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


# ==================== 3. A person confirms or changes each match ====================

class MatchUpdate(BaseModel):
    supplier_name: Optional[str] = None
    product_name: Optional[str] = None
    spec: Optional[str] = None
    unit: Optional[str] = None
    unit_price: Optional[float] = None
    currency: Optional[str] = None
    price_list_id: Optional[int] = None
    price_list_name: Optional[str] = None
    price_list_date: Optional[str] = None
    rfq: bool = False
    confirmed: bool = False


@router.put("/{ai_tender_id}/supplier-quotes/matches/{item_id}")
async def update_match(ai_tender_id: int, item_id: int, body: MatchUpdate,
                        current_user: dict = Depends(get_current_user)):
    """Confirm a match as-is, change it (pick a different product from the catalog), or mark it
    as needing an RFQ (no usable match)."""
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        row = _get_row(conn, ai_tender_id)
        if not row or not row["matches"]:
            raise HTTPException(400, "Run matching first")
        matches = json.loads(row["matches"])
        found = False
        for m in matches:
            if m["item_id"] != item_id:
                continue
            found = True
            if body.rfq:
                m.update(supplier_name=None, product_name=None, spec=None, unit=None, unit_price=None,
                         currency=None, price_list_id=None, price_list_name=None, price_list_date=None,
                         verdict="no_match", status="rfq")
            elif body.confirmed:
                m["status"] = "confirmed"
            else:
                for field in ("supplier_name", "product_name", "spec", "unit", "unit_price", "currency",
                              "price_list_id", "price_list_name", "price_list_date"):
                    v = getattr(body, field)
                    if v is not None:
                        m[field] = v
                m["status"] = "changed"
            break
        if not found:
            raise HTTPException(404, "Item not found")
        conn.execute("UPDATE s08_quotes SET matches = ? WHERE ai_tender_id = ?", (json.dumps(matches), ai_tender_id))
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


# ==================== 4. Code builds the cost Excel ====================

class CostLineAdj(BaseModel):
    type: str = "pct"  # "pct" of goods subtotal, or "flat" amount
    value: float = 0


class CostSheetRequest(BaseModel):
    freight: CostLineAdj = CostLineAdj()
    taxes_duties: CostLineAdj = CostLineAdj()
    installation: CostLineAdj = CostLineAdj()
    contingency: CostLineAdj = CostLineAdj()
    fx_from: str = ""
    fx_to: str = ""
    fx_rate: float = 1.0


def _adj(a: CostLineAdj, base: float) -> float:
    return base * a.value / 100 if a.type == "pct" else a.value


def _write_cost_sheet_xlsx(ai_tender_id: int, tender_title: str, priced: list[dict], needs_rfq: list[dict],
                            body: CostSheetRequest, goods_subtotal: float, freight: float, taxes: float,
                            installation: float, contingency: float, total_src: float, total_target: float) -> str:
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cost Sheet"
    bold = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="DDEBF7")

    ws["A1"] = tender_title or f"Tender {ai_tender_id}"
    ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = "Cost sheet - no margin, no selling price"
    ws["A2"].font = Font(italic=True, color="666666")
    ws["A3"] = f"Generated {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    if body.fx_from and body.fx_to:
        ws["A4"] = f"FX rate used: 1 {body.fx_from} = {body.fx_rate} {body.fx_to}"

    headers = ["#", "Item", "Qty", "Unit", "Supplier", "Product", "Spec", "Unit price", "Currency",
               "Line subtotal", f"Line subtotal ({body.fx_to or 'base'})", "Price list", "Price list date", "Match"]
    header_row = 6
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=c, value=h)
        cell.font = bold
        cell.fill = header_fill

    r = header_row + 1
    for i, m in enumerate(priced, start=1):
        it = m["tender_item"]
        qty = it.get("quantity") or 0
        price = m.get("unit_price") or 0
        sub = qty * price
        ws.cell(r, 1, i)
        ws.cell(r, 2, it.get("name", ""))
        ws.cell(r, 3, qty)
        ws.cell(r, 4, it.get("unit", ""))
        ws.cell(r, 5, m.get("supplier_name") or "")
        ws.cell(r, 6, m.get("product_name") or "")
        ws.cell(r, 7, m.get("spec") or "")
        ws.cell(r, 8, price)
        ws.cell(r, 9, m.get("currency") or "")
        ws.cell(r, 10, sub)
        ws.cell(r, 11, sub * (body.fx_rate or 1.0))
        ws.cell(r, 12, m.get("price_list_name") or "")
        ws.cell(r, 13, (m.get("price_list_date") or "")[:10])
        ws.cell(r, 14, m.get("verdict", ""))
        r += 1

    r += 1
    summary_rows = [
        ("Goods subtotal", goods_subtotal),
        (f"Freight ({body.freight.type} {body.freight.value})", freight),
        (f"Taxes & duties ({body.taxes_duties.type} {body.taxes_duties.value})", taxes),
        (f"Installation ({body.installation.type} {body.installation.value})", installation),
        (f"Contingency ({body.contingency.type} {body.contingency.value})", contingency),
        ("TOTAL (source currency)", total_src),
    ]
    for label, value in summary_rows:
        ws.cell(r, 9, label).font = bold
        ws.cell(r, 10, value)
        r += 1
    if body.fx_to:
        ws.cell(r, 9, f"TOTAL ({body.fx_to})").font = bold
        ws.cell(r, 10, total_target)

    for col, width in zip("ABCDEFGHIJKLMN", [4, 28, 8, 8, 20, 24, 24, 11, 9, 14, 16, 20, 14, 12]):
        ws.column_dimensions[col].width = width

    if needs_rfq:
        ws2 = wb.create_sheet("Needs RFQ")
        ws2.append(["Item", "Qty", "Unit", "Specification", "Note"])
        for c in range(1, 6):
            ws2.cell(1, c).font = bold
        for m in needs_rfq:
            it = m["tender_item"]
            ws2.append([it.get("name", ""), it.get("quantity", 0), it.get("unit", ""),
                        it.get("specification", ""), "No confirmed supplier match - send an RFQ"])
        for col, width in zip("ABCDE", [28, 8, 8, 40, 32]):
            ws2.column_dimensions[col].width = width

    folder = os.path.join(FILES_DIR, str(ai_tender_id))
    os.makedirs(folder, exist_ok=True)
    stored = "cost_sheet.xlsx"
    wb.save(os.path.join(folder, stored))
    return stored


@router.post("/{ai_tender_id}/supplier-quotes/cost-sheet")
async def build_cost_sheet(ai_tender_id: int, body: CostSheetRequest,
                            current_user: dict = Depends(get_current_user)):
    """Deterministically builds the cost Excel from the confirmed matches: qty x unit price, freight,
    taxes and duties, installation, contingency, currency conversion with the rate shown, every line
    linked to its source. No margin, no selling price."""
    conn = db()
    try:
        tender = td._owned(conn, ai_tender_id, current_user)
        row = _get_row(conn, ai_tender_id)
        if not row or not row["matches"]:
            raise HTTPException(400, "Run matching first")
        matches = json.loads(row["matches"])
        title = tender["title"]
    finally:
        conn.close()

    priced = [m for m in matches if m.get("unit_price") is not None and m.get("status") != "rfq"]
    needs_rfq = [m for m in matches if m.get("unit_price") is None or m.get("status") == "rfq"]
    goods_subtotal = sum((m["tender_item"].get("quantity") or 0) * (m.get("unit_price") or 0) for m in priced)
    freight = _adj(body.freight, goods_subtotal)
    taxes = _adj(body.taxes_duties, goods_subtotal)
    installation = _adj(body.installation, goods_subtotal)
    contingency = _adj(body.contingency, goods_subtotal + freight + taxes + installation)
    total_src = goods_subtotal + freight + taxes + installation + contingency
    total_target = total_src * (body.fx_rate or 1.0)

    stored_name = _write_cost_sheet_xlsx(ai_tender_id, title, priced, needs_rfq, body, goods_subtotal,
                                          freight, taxes, installation, contingency, total_src, total_target)

    conn = db()
    try:
        conn.execute(
            "UPDATE s08_quotes SET cost_params = ?, cost_built_at = CURRENT_TIMESTAMP, cost_stored_name = ? "
            "WHERE ai_tender_id = ?",
            (json.dumps(body.model_dump()), stored_name, ai_tender_id),
        )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


@router.get("/{ai_tender_id}/supplier-quotes/cost-sheet/file")
async def download_cost_sheet(ai_tender_id: int, current_user: dict = Depends(get_current_user)):
    conn = db()
    try:
        _owned_or_ceo(conn, ai_tender_id, current_user)
        row = _get_row(conn, ai_tender_id)
    finally:
        conn.close()
    if not row or not row["cost_stored_name"]:
        raise HTTPException(404, "No cost sheet built yet")
    path = os.path.join(FILES_DIR, str(ai_tender_id), row["cost_stored_name"])
    if not os.path.isfile(path):
        raise HTTPException(404, "File missing from storage")
    return FileResponse(
        path, filename=f"tender_{ai_tender_id}_cost_sheet.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ==================== 5. Send the cost sheet to the CEO for approval ====================

class SendToCeoRequest(BaseModel):
    note: str = ""


@router.post("/{ai_tender_id}/supplier-quotes/send-to-ceo")
async def send_to_ceo(ai_tender_id: int, body: SendToCeoRequest,
                       current_user: dict = Depends(get_current_user)):
    """Sends the built cost sheet to the CEO who approved this tender, for approval. Safe to call
    again after a rejection - it clears the previous decision and re-queues it."""
    conn = db()
    try:
        td._owned(conn, ai_tender_id, current_user)
        row = _get_row(conn, ai_tender_id)
        if not row or not row["cost_stored_name"]:
            raise HTTPException(400, "Build the cost sheet first")
        if _ceo_user_id(conn, ai_tender_id) is None:
            raise HTTPException(400, "This tender has no CEO approver on record")
        conn.execute(
            "UPDATE s08_quotes SET ceo_status = 'pending', ceo_sent_at = CURRENT_TIMESTAMP, "
            "ceo_sent_by = ?, ceo_note = ?, ceo_decided_at = NULL, ceo_decided_by = NULL, "
            "ceo_decision_note = NULL WHERE ai_tender_id = ?",
            (current_user.get("username", ""), body.note, ai_tender_id),
        )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()


class CeoApprovalItem(BaseModel):
    ai_tender_id: int
    title: Optional[str] = None
    agency: Optional[str] = None
    reference: Optional[str] = None
    deadline: Optional[str] = None
    sent_at: str
    sent_by: Optional[str] = None
    note: str = ""


@router.get("/supplier-quotes/ceo-approvals", response_model=List[CeoApprovalItem])
async def list_ceo_approvals(current_user: dict = Depends(get_current_user)):
    """For the CEO: S08 cost sheets waiting for their approval, on tenders they approved."""
    conn = db()
    try:
        rows = conn.execute(
            """
            SELECT q.ai_tender_id, q.ceo_sent_at, q.ceo_sent_by, q.ceo_note,
                   ai.title, ai.agency, ai.reference, ai.deadline
            FROM s08_quotes q
            JOIN ai_tenders ai ON ai.id = q.ai_tender_id
            JOIN approved_tenders at ON at.id = ai.approved_tender_id
            WHERE q.ceo_status = 'pending' AND at.approved_by_user_id = ?
            ORDER BY q.ceo_sent_at
            """,
            (current_user["id"],),
        ).fetchall()
        return [
            {
                "ai_tender_id": r["ai_tender_id"],
                "title": r["title"], "agency": r["agency"], "reference": r["reference"], "deadline": r["deadline"],
                "sent_at": r["ceo_sent_at"], "sent_by": r["ceo_sent_by"], "note": r["ceo_note"] or "",
            }
            for r in rows
        ]
    finally:
        conn.close()


class CeoDecisionRequest(BaseModel):
    approve: bool
    note: str = ""


@router.post("/{ai_tender_id}/supplier-quotes/ceo-decision")
async def ceo_decision(ai_tender_id: int, body: CeoDecisionRequest,
                        current_user: dict = Depends(get_current_user)):
    """The CEO approves or rejects the cost sheet sent to them."""
    conn = db()
    try:
        if _ceo_user_id(conn, ai_tender_id) != current_user["id"]:
            raise HTTPException(403, "You don't have access to this tender")
        row = _get_row(conn, ai_tender_id)
        if not row or row["ceo_status"] != "pending":
            raise HTTPException(400, "Nothing is waiting for your decision on this tender")
        conn.execute(
            "UPDATE s08_quotes SET ceo_status = ?, ceo_decided_at = CURRENT_TIMESTAMP, "
            "ceo_decided_by = ?, ceo_decision_note = ? WHERE ai_tender_id = ?",
            ("approved" if body.approve else "rejected", current_user.get("username", ""), body.note, ai_tender_id),
        )
        conn.commit()
        return _state_out(_get_row(conn, ai_tender_id), ai_tender_id)
    finally:
        conn.close()
