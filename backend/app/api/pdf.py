from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_scopes
from app.core.config import Settings, get_settings
from app.db.session import get_tenant_db
from app.integrations.garage import StorageNotConfiguredError
from app.integrations.pdf_service import PdfServiceNotConfiguredError
from app.models.tax_year import PlanDocument
from app.schemas.auth import AuthContext
from app.schemas.pdf import BrandingIn, PlanDocumentOut
from app.services.pdf import generate_plan_pdf, upsert_branding

router = APIRouter(tags=["pdf"])


@router.put("/admin/branding")
async def put_branding(
    payload: BrandingIn,
    ctx: AuthContext = Depends(require_scopes(("taxplan:admin",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> dict[str, str]:
    try:
        branding = await upsert_branding(db, workspace_id=ctx.workspace_id, payload=payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"id": str(branding.id)}


@router.get("/plans/{plan_tax_year_id}/pdf", response_model=list[PlanDocumentOut])
async def list_plan_pdfs(
    plan_tax_year_id: UUID,
    _ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> list[PlanDocument]:
    """Versioned, hashed plan PDFs for a plan year (newest first). RLS scopes
    to the workspace. POST generates a new version; GET lists what's stored."""
    rows = await db.scalars(
        select(PlanDocument)
        .where(PlanDocument.client_tax_year_id == plan_tax_year_id)
        .order_by(PlanDocument.version.desc())
    )
    return list(rows.all())


@router.post("/plans/{plan_tax_year_id}/pdf", response_model=PlanDocumentOut)
async def post_plan_pdf(
    plan_tax_year_id: UUID,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
) -> PlanDocument:
    try:
        return await generate_plan_pdf(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            plan_tax_year_id=plan_tax_year_id,
            settings=settings,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PdfServiceNotConfiguredError as exc:
        # TPO-SILENT-9: no PDF service and no dev opt-out. Nothing was
        # rendered or stored; answer 503 so the client knows this is a
        # server configuration problem, not a missing plan.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PDF service is not configured",
        ) from exc
    except StorageNotConfiguredError as exc:
        # TPO-SILENT-A-N1: PDF service configured but no storage credentials
        # and no dev opt-out. The render happened but nothing was stored and
        # no PlanDocument row was written; answer 503 (the same answer the
        # upload route gives, TPO-SILENT-7) so the client knows this is a
        # server configuration problem, not a missing plan.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="file storage is not configured",
        ) from exc
