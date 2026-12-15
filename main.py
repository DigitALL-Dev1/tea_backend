"""Lumen development API. Replace bootstrap auth with GAXIS M1 for production."""
import os
from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from api.get_tender import router as tender_router
from api.auth import router as auth_router
from api.bid_request import router as bid_request_router
from api.approved_tenders import router as approved_tenders_router
from api.ai_tenders import router as ai_tenders_router
from api.tender_documents import router as tender_documents_router
from api.proposal_export import router as proposal_export_router
from api.knowledge_base import router as knowledge_base_router
from api.dashboard import router as dashboard_router
from api.search_settings import router as search_settings_router
from api.ai_score import router as ai_score_router
from api.optin_partners import router as optin_partners_router, partners_router
from api.suppliers import router as suppliers_router
from api.supplier_quotes import router as supplier_quotes_router
from api.submission import router as submission_router
from api.tender_mail import router as tender_mail_router


# Load environment variables
load_dotenv()

# Create FastAPI app
app = FastAPI(title="Gaxis Lumen API", version="1.0.0")

# Global exception handler for better debugging


# CORS configuration
FRONTEND_ORIGINS = [origin.strip() for origin in os.getenv("FRONTEND_ORIGINS", "").split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
    max_age=3600,
)

# Include routers
app.include_router(auth_router, prefix="/api/v1/auth", tags=["Authentication"])
app.include_router(bid_request_router, prefix="/api/v1/bid-requests", tags=["Bid Requests"])
app.include_router(approved_tenders_router, prefix="/api/v1/approved-tenders", tags=["Approved Tenders"])
app.include_router(proposal_export_router, prefix="/api/v1/ai-tenders", tags=["Proposal Export"])
# Registered before ai_tenders_router: their literal "/supplier-quotes" and "/submission" paths
# would otherwise be swallowed by ai_tenders_router's GET /{ai_tender_id} (all one path segment deep).
app.include_router(supplier_quotes_router, prefix="/api/v1/ai-tenders", tags=["Supplier Quotes"])
app.include_router(submission_router, prefix="/api/v1/ai-tenders", tags=["Submission"])
app.include_router(ai_tenders_router, prefix="/api/v1/ai-tenders", tags=["AI Tenders"])
app.include_router(tender_documents_router, prefix="/api/v1/ai-tenders", tags=["Tender Documents"])
app.include_router(dashboard_router, prefix="/api/v1/dashboard", tags=["Dashboard"])
app.include_router(search_settings_router, prefix="/api/v1/settings", tags=["Settings"])
app.include_router(tender_router, prefix="/api/v1/tenders", tags=["Tenders"])
app.include_router(ai_score_router, prefix="/api/v1/ai-score", tags=["AI Score"])
app.include_router(partners_router, prefix="/api/v1/partners", tags=["Partners"])
app.include_router(knowledge_base_router, prefix="/api/v1/knowledge-base", tags=["Knowledge Base"])
app.include_router(optin_partners_router, prefix="/api/v1/optin-partners", tags=["Opt-in & Partners"])
app.include_router(suppliers_router, prefix="/api/v1/suppliers", tags=["Suppliers"])
app.include_router(tender_mail_router, prefix="/api/v1/tender-mail", tags=["Tender Mail"])

# Opt-in screenshots and partner written confirmations uploaded in the Opt-in & Partners stage.
UPLOADS_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOADS_DIR), name="uploads")


@app.get("/")
async def root():
    """Root endpoint."""
    return {"message": "Gaxis Lumen API", "status": "running"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8001, reload=True)
