"""GREEN's supplier directory - used to draft a request-for-quotation email to a named supplier.
A real table now (used to be a hardcoded placeholder list); S08 Supplier Quotes does NOT read from
here - its own price lists are uploaded directly in that module, not tied to this directory.
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api import tender_documents as td
from api.auth import get_current_user
from api.optin_partners import _ask_claude, _tender, _tender_text
from api.optin_partners import db as _optin_db

router = APIRouter()

# the same six suppliers the old placeholder API returned, kept once as a starting point
_SEED_SUPPLIERS = [
    ("Pacific Trading Co.", "Papua New Guinea", "Construction Materials", "sales@pacifictrading.com", 4.5),
    ("Highlands Logistics Ltd.", "Papua New Guinea", "Freight & Logistics", "info@highlandslogistics.com", 4.2),
    ("Coral Sea Office Supplies", "Fiji", "Office Supplies", "orders@coralseaoffice.com", 4.0),
    ("Southern Cross IT Solutions", "Australia", "IT Equipment", "hello@southerncrossit.com", 4.7),
    ("Melanesia Medical Supplies", "Papua New Guinea", "Medical Supplies", "contact@melanesiamed.com", 4.3),
]


def db():
    return td.db()


def init_table():
    conn = db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS suppliers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            country TEXT,
            category TEXT,
            contact_email TEXT,
            rating REAL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    if not conn.execute("SELECT 1 FROM suppliers LIMIT 1").fetchone():
        conn.executemany(
            "INSERT INTO suppliers (name, country, category, contact_email, rating) VALUES (?, ?, ?, ?, ?)",
            _SEED_SUPPLIERS,
        )
    conn.commit()
    conn.close()


init_table()


class Supplier(BaseModel):
    id: int
    name: str
    country: str
    category: str
    contact_email: str
    rating: float


@router.get("", response_model=list[Supplier])
async def list_suppliers(current_user: dict = Depends(get_current_user)):
    """GREEN's supplier directory."""
    conn = db()
    try:
        rows = conn.execute("SELECT * FROM suppliers ORDER BY name").fetchall()
        return [Supplier(**dict(r)) for r in rows]
    finally:
        conn.close()


SUPPLIER_EMAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "products": {
            "type": "array",
            "description": "Products/services from the tender that we need to source from this supplier",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "quantity": {"type": "string", "description": "Quantity and unit from the tender, or '' if not stated"},
                    "specification": {"type": "string", "description": "Key technical specs from the tender, or '' if none"},
                },
                "required": ["name", "quantity", "specification"],
                "additionalProperties": False,
            },
        },
        "subject": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["products", "subject", "body"],
    "additionalProperties": False,
}


class SupplierEmailIn(BaseModel):
    supplier_id: int


@router.post("/draft-email/{approved_id}")
async def ai_draft_supplier_email(
    approved_id: int, body: SupplierEmailIn, current_user: dict = Depends(get_current_user)
):
    """AI drafts a quotation-request email to the chosen supplier from the tender + supplier data.
    Not saved and not sent - the user reviews and edits it."""
    conn = db()
    try:
        supplier = conn.execute("SELECT * FROM suppliers WHERE id = ?", (body.supplier_id,)).fetchone()
    finally:
        conn.close()
    if not supplier:
        raise HTTPException(404, "Supplier not found")
    conn = _optin_db()
    tender = _tender(conn, approved_id, current_user)
    conn.commit()
    conn.close()

    supplier_text = "\n".join(
        f"{k}: {v}" for k, v in dict(supplier).items() if k not in ("id", "created_at")
    )
    return await _ask_claude(
        "You help GREEN DigitALL, a solar and renewable-energy company, source goods for a UN tender. "
        "First list the products/services from the tender that this supplier could provide, given its "
        "category, with quantities and key specifications exactly as stated in the tender. Then write a "
        "request-for-quotation email to the supplier: a 2-3 sentence project summary (agency, what is "
        "being procured, delivery location, submission deadline if known), the list of products with "
        "quantity and specs, and ask for unit prices, delivery time to the delivery location, warranty, "
        "and quote validity. Polite, concise, plain text, sign off as 'GREEN DigitALL Bid Team'. Use only "
        "facts from the inputs; never invent quantities or specs.",
        f"<tender>\n{_tender_text(tender)}\n</tender>\n\n<supplier>\n{supplier_text}\n</supplier>",
        SUPPLIER_EMAIL_SCHEMA,
    )
