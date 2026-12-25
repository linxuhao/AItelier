"""GET /api/usage/status: each model provider account's quota (core.usage_status).

Readers only (`authz.require_reader`): the owner's session, the steward and every
registered driver token (design usage-status r3 section 9; drivers read it through
their usage_status tool, owner 2026-12-14). The answer is the poll job's last
snapshot: a read never makes a provider request. `tokens` is what the platform's own model
calls used (core.token_usage).
"""
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from api import authz
from core import token_usage, usage_status

router = APIRouter(prefix="/api/usage", tags=["Usage"])


@router.get("/status", dependencies=[Depends(authz.require_reader)])
def status():
    return JSONResponse({**usage_status.snapshot(), "tokens": token_usage.summary()},
                        headers={"Cache-Control": "private, no-store"})
