from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_scopes
from app.core.config import Settings, get_settings
from app.db.session import get_tenant_db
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
    # TPO-LOSTREPLY-FIX-3: optional client key, passed through as the gateway
    # Idempotency-Key so a retried propose-plan is deduped at the gateway
    # instead of re-billing. Absent keeps today's per-call uuid4 behaviour.
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Propose-only: returns a prioritized plan (engine-computed savings + an
    LLM-authored narrative). Never writes a strategy — the advisor applies via
    the existing approval path."""
    try:
        return await propose_plan(
            db,
            workspace_id=ctx.workspace_id,
            client_tax_year_id=client_tax_year_id,
            settings=settings,
            illustrative_amount_cents=illustrative_amount_cents,
            idempotency_key=idempotency_key,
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
