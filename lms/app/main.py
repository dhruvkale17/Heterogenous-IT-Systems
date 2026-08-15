import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .models import create_db_and_tables
from .api import approvals_router, auth_router, leaves_router
from .seed import seed
from .sso import sso_router

WEB_ORIGIN = os.getenv("LMS_WEB_URL", "http://localhost:5173")

app = FastAPI(title="Leave Management System")

# The browser agent drives the SPA on a different port, so cookies must survive
# cross-origin XHR.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[WEB_ORIGIN, "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(sso_router)
app.include_router(leaves_router)
app.include_router(approvals_router)


@app.on_event("startup")
def on_startup() -> None:
    create_db_and_tables()
    seed()


@app.get("/api/health")
def health():
    return {"ok": True}
