from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_user_bearer, require_scopes
from app.core.config import Settings, get_settings
from app.db.session import get_tenant_db
from app.integrations.accounting_ops import (
    AccountingOpsAuthError,
    AccountingOpsDisabledError,
    AccountingOpsUnavailableError,
    AccountingOpsWorkspaceNotFoundError,
)
from app.models.entity import BusinessEntity
from app.schemas.auth import AuthContext
from app.schemas.entity import BookToTaxAdjustmentIn, BusinessEntityIn, BusinessEntityOut
from app.services.entities import (
    create_entity,
    delete_entity,
    list_entities,
    set_book_to_tax_adjustment,
    sync_entity_from_accounting_ops,
)

router = APIRouter(prefix="/clients/tax-years", tags=["business-entities"])


@router.get("/{tax_year_id}/business-entities", response_model=list[BusinessEntityOut])
async def get_entities(
    tax_year_id: UUID,
    _ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> list[BusinessEntity]:
    return await list_entities(db, client_tax_year_id=tax_year_id)


@router.post(
    "/{tax_year_id}/business-entities", response_model=BusinessEntityOut, status_code=201
)
async def post_entity(
    tax_year_id: UUID,
    payload: BusinessEntityIn,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
    caller_bearer: str | None = Depends(get_user_bearer),
) -> BusinessEntity:
    """Create a business entity. An Accounting-Ops link is verified against AO
    with the caller's own bearer before it is stored; a workspace the caller
    cannot see is refused (403). An Accounting-Ops outage (no answer) is a
    retryable 503, never that 403 (TPO-ERRMASK-FIX-1b)."""
    try:
        return await create_entity(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            client_tax_year_id=tax_year_id,
            payload=payload,
            caller_bearer=caller_bearer,
            caller_claims=ctx.claims,
            settings=settings,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except AccountingOpsUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.delete("/{tax_year_id}/business-entities/{entity_id}", status_code=204)
async def remove_entity(
    tax_year_id: UUID,
    entity_id: UUID,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> None:
    try:
        await delete_entity(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            entity_id=entity_id,
            client_tax_year_id=tax_year_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{tax_year_id}/business-entities/{entity_id}/sync-accounting-ops")
async def sync_entity_accounting_ops(
    tax_year_id: UUID,
    entity_id: UUID,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Pull the linked Accounting-Ops workspace's P&L net income into this
    entity. Gated: 503 if the integration is off, 502 if AO is unreachable or
    hasn't yet authorized the Tax-Planning-Ops federation actor."""
    try:
        return await sync_entity_from_accounting_ops(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            entity_id=entity_id,
            settings=settings,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except AccountingOpsWorkspaceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AccountingOpsDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except (AccountingOpsAuthError, AccountingOpsUnavailableError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


# JSON permits the literals NaN / Infinity / -Infinity; strict JSON does not.
# FastAPI's default 422 handler echoes the rejected value back, and starlette
# renders its responses with allow_nan=False, so a NaN that reaches the model
# turns a "refused" answer into a 500. This dependency fails the request first
# with a clean 422 that never echoes the value (TPO-MSD2-T2).
_NON_JSON_LITERALS = ("NaN", "Infinity", "-Infinity")


def _contains_non_json_literal(value: Any) -> bool:
    if isinstance(value, float):
        return value != value or value in (float("inf"), float("-inf"))
    if isinstance(value, dict):
        return any(_contains_non_json_literal(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_non_json_literal(item) for item in value)
    return False


async def reject_non_json_literals(request: Request) -> None:
    body = await request.body()
    if not body:
        return
    try:
        parsed: Any = json.loads(body)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="request body is not valid JSON",
        ) from exc
    if _contains_non_json_literal(parsed):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "request body must be strict JSON: the literals "
                + ", ".join(_NON_JSON_LITERALS)
                + " are not accepted as money"
            ),
        )


@router.post("/{tax_year_id}/business-entities/{entity_id}/book-to-tax-adjustment")
async def set_entity_book_to_tax(
    tax_year_id: UUID,
    entity_id: UUID,
    payload: BookToTaxAdjustmentIn,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    _strict_json: None = Depends(reject_non_json_literals),
) -> dict[str, object]:
    """Set the net Schedule M-1 book-to-tax adjustment (book net income →
    corporate taxable income) on a C-corp entity — reconciles a synced book
    figure to taxable income."""
    try:
        return await set_book_to_tax_adjustment(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            entity_id=entity_id,
            adjustment_cents=payload.book_to_tax_adjustment_cents,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
