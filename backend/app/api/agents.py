from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_scopes
from app.core.config import Settings, get_settings
from app.db.session import get_tenant_db
from app.integrations.llm import (
    CLIENT_KEY_ERROR,
    client_idempotency_key_is_valid,
    namespaced_idempotency_key,
)
from app.schemas.auth import AuthContext
from app.services.book_scan import scan_book
from app.services.planning_agent import propose_plan
from app.services.strategist import generate_strategist_memo

router = APIRouter(prefix="/agents", tags=["agents"])


@router.get("/scan-book")
async def get_scan_book(
    limit: int = 25,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> list[dict[str, object]]:
    return await scan_book(db, ctx.workspace_id, limit)


@router.post("/clients/{client_tax_year_id}/propose-plan")
async def post_propose_plan(
    client_tax_year_id: UUID,
    illustrative_amount_cents: int | None = None,
    # TPO-LOSTREPLY-FIX-3 (R2): optional client key; validated here and passed
    # to the gateway as a workspace/tax-year-NAMESPACED digest (never the raw
    # header), so a retried propose-plan is deduped at the gateway without
    # letting two workspaces collide. Absent keeps today's uuid4 behaviour.
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Propose-only: returns a prioritized plan (engine-computed savings + an
    LLM-authored narrative). Never writes a strategy — the advisor applies via
    the existing approval path.

    TPO-LOSTREPLY-FIX-3 (R2): a supplied Idempotency-Key must match
    [A-Za-z0-9._:-]{1,128} or the request is a 400 with ZERO LLM calls; the
    gateway then receives the workspace/tax-year-namespaced digest of it,
    never the raw header (all workspaces share one gateway key)."""
    if idempotency_key is not None and not client_idempotency_key_is_valid(idempotency_key):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=CLIENT_KEY_ERROR)
    gateway_key = (
        namespaced_idempotency_key(
            "propose_plan", ctx.workspace_id, client_tax_year_id, idempotency_key
        )
        if idempotency_key is not None
        else None
    )
    try:
        return await propose_plan(
            db,
            workspace_id=ctx.workspace_id,
            client_tax_year_id=client_tax_year_id,
            settings=settings,
            illustrative_amount_cents=illustrative_amount_cents,
            idempotency_key=gateway_key,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/clients/tax-years/{tax_year_id}/strategist")
async def get_strategist_memo(
    tax_year_id: UUID,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """AI tax-strategist: optimizer-driven findings (Roth fill, S-corp salary,
    opportunity levers, IRMAA cliffs) + an LLM-authored prioritized memo. Every
    figure is engine-computed; the model only narrates."""
    try:
        return await generate_strategist_memo(
            db, workspace_id=ctx.workspace_id, tax_year_id=tax_year_id, settings=settings
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
