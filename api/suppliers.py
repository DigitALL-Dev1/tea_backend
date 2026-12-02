"""Dummy Suppliers API – placeholder supplier directory for the agency portal opt-in flow.
Returns a static list for now; swap for a real table/register once requirements are confirmed.
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.auth import get_current_user
from api.optin_partners import _ask_claude, _tender, _tender_text, db

router = APIRouter()


class Supplier(BaseModel):
    id: int
    name: str
    country: str
    category: str
    contact_email: str
    rating: float


DUMMY_SUPPLIERS: list[Supplier] = [
    Supplier(id=1, name="Pacific Trading Co.", country="Papua New Guinea", category="Construction Materials", contact_email="sales@pacifictrading.com", rating=4.5),
    Supplier(id=2, name="Highlands Logistics Ltd.", country="Papua New Guinea", category="Freight & Logistics", contact_email="info@highlandslogistics.com", rating=4.2),
    Supplier(id=3, name="Coral Sea Office Supplies", country="Fiji", category="Office Supplies", contact_email="orders@coralseaoffice.com", rating=4.0),
    Supplier(id=4, name="Southern Cross IT Solutions", country="Australia", category="IT Equipment", contact_email="hello@southerncrossit.com", rating=4.7),
    Supplier(id=5, name="Melanesia Medical Supplies", country="Papua New Guinea", category="Medical Supplies", contact_email="contact@melanesiamed.com", rating=4.3),
    Supplier(id=6, name="Zain Israr", country="Papua New Guinea", category="General Supplies", contact_email="zainisrar2007@gmail.com", rating=4.8),
]


@router.get("", response_model=list[Supplier])
async def list_suppliers(current_user: dict = Depends(get_current_user)):
    """Dummy endpoint returning a static supplier directory."""
    return DUMMY_SUPPLIERS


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
    Not saved and not sent – the user reviews and edits it."""
    supplier = next((s for s in DUMMY_SUPPLIERS if s.id == body.supplier_id), None)
    if not supplier:
        raise HTTPException(404, "Supplier not found")
    conn = db()
    tender = _tender(conn, approved_id, current_user)
    conn.commit()
    conn.close()

    supplier_text = "\n".join(f"{k}: {v}" for k, v in supplier.model_dump().items() if k != "id")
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
