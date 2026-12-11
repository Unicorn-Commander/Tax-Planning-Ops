from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import require_scopes
from app.core.config import Settings, get_settings
from app.db.session import get_tenant_db
from app.integrations.garage import StorageNotConfiguredError
from app.models.tax_year import ClientTaxYear, ExtractedReturn
from app.schemas.auth import AuthContext
from app.schemas.extraction import (
    ClientTaxYearCreate,
    ClientTaxYearRead,
    ConfirmReturnRequest,
    ConfirmReturnResponse,
    CorrectFieldRequest,
    ExtractedFieldRead,
    ExtractedReturnListItem,
    ExtractedReturnRead,
)
from app.services.audit import append_audit_event
from app.services.extraction import (
    UploadTooLargeError,
    confirm_return,
    correct_field,
    create_tax_year,
    get_extracted_return,
    masked_extracted_return_dict,
    return_uploader_uc_uid,
    upload_return_document,
)
from app.services.pii_mask import pii_field_names, sanitize_field_text

router = APIRouter(tags=["returns"])


@router.post("/client-tax-years", response_model=ClientTaxYearRead, status_code=201)
async def post_client_tax_year(
    payload: ClientTaxYearCreate,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> ClientTaxYear:
    try:
        return await create_tax_year(db, ctx.workspace_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/client-tax-years/{client_tax_year_id}/documents/form-1040",
    response_model=ExtractedReturnRead,
    status_code=201,
)
async def post_form1040_document(
    request: Request,
    client_tax_year_id: UUID,
    file: UploadFile = File(...),
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Upload the source 1040 and run extraction. B-3 (review 4621): the
    response is the MASKED detail payload (``masked_extracted_return_dict``),
    never the raw ORM row - the uploader passes the role rule for a reveal,
    but "full values only with reveal=full + one audit row" holds for this
    route too: no flag, no full values, no unaudited reveal."""
    if file.content_type not in {"application/pdf", "application/octet-stream", None}:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="PDF required",
        )
    # The exact cap is on the FILE bytes, enforced by the upload service's
    # chunked read with a running cap (TPO-UP-1 / R4-2): a file of exactly
    # MAX_UPLOAD_BYTES is accepted, one byte more raises UploadTooLargeError
    # (413). The body-level gate (app.middleware.upload_cap) already bounds
    # memory before this handler runs, so the handler must NOT compare the
    # whole multipart length (file + framing) against the file cap.
    try:
        extracted = await upload_return_document(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            client_tax_year_id=client_tax_year_id,
            upload=file,
            settings=settings,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except StorageNotConfiguredError as exc:
        # TPO-SILENT-7: no storage credentials and no dev opt-out. The upload
        # was refused before anything was stored or written; answer 503 so the
        # client knows this is a server configuration problem, not a bad file.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="file storage is not configured",
        ) from exc
    except UploadTooLargeError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return masked_extracted_return_dict(extracted)


@router.get("/extracted-returns", response_model=list[ExtractedReturnListItem])
async def list_extracted_returns(
    client_id: UUID,
    _ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> list[ExtractedReturnListItem]:
    """Extracted returns for a client (one per tax year). RLS scopes to the
    workspace; we additionally filter to the requested client.

    TPO-OCR-MASK-1 (CLOP-1210A-144 A): a LIST response carries NO OCR text -
    the item model has no ``extraction_raw`` at all, so no advisor (or anyone
    with the advisor scope) can sweep every client's raw 1040 transcription,
    SSN/TIN boxes included, from one list call. The raw payload is served only
    by the detail route, role-gated and masked.

    A-1 (review 4621): the extraction-failure banner on the review screen
    reads the OCR ``reason`` and failed ``page_errors`` from the LIST item;
    those two NON-PII diagnostics are exposed as ``extraction_reason`` /
    ``extraction_page_errors`` instead of the raw payload (the OCR reason
    never carries document content, see integrations/ocr_qwenvl.py; it is
    shape-masked anyway)."""
    rows = await db.scalars(
        select(ExtractedReturn)
        .join(ClientTaxYear, ExtractedReturn.client_tax_year_id == ClientTaxYear.id)
        .where(ClientTaxYear.client_id == client_id)
        .options(selectinload(ExtractedReturn.fields))
        .order_by(ExtractedReturn.created_at.desc())
    )
    items: list[ExtractedReturnListItem] = []
    for row in rows.all():
        item = ExtractedReturnListItem.model_validate(row)
        for field in item.fields:
            field.value_text = sanitize_field_text(field.field_key, field.value_text)
        raw = row.extraction_raw or {}
        reason = raw.get("reason")
        item.extraction_reason = (
            sanitize_field_text("", reason) if isinstance(reason, str) else None
        )
        item.extraction_page_errors = [
            page for page in (raw.get("page_errors") or []) if isinstance(page, int)
        ]
        items.append(item)
    return items


@router.get("/extracted-returns/{extracted_return_id}", response_model=ExtractedReturnRead)
async def get_return(
    extracted_return_id: UUID,
    # TPO-OCR-MASK-1: the raw OCR is masked (last 4 only) by default; a caller
    # who works the return asks for the full values with the explicit flag,
    # and that read writes exactly one audit row (field names, never values).
    reveal: Literal["masked", "full"] = Query("masked"),
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> ExtractedReturn | dict[str, Any]:
    """One extracted return. TPO-OCR-MASK-1 (CLOP-1210A-144 B): extraction_raw
    is served MASKED to every caller; the full values go only to a role that
    works the return - ``taxplan:admin``, or the advisor who uploaded it (the
    actor of its ``return_document_uploaded`` audit row; the model keeps no
    other per-return assignment) - and only with ``reveal=full``, which
    appends one audit event naming the revealed fields and NEVER their values.
    B-4 (review 4621): a caller who does not work the return asking for
    ``reveal=full`` is REFUSED with 403 - a silent downgrade to masked would
    hide the authorisation failure from the client."""
    try:
        extracted = await get_extracted_return(db, extracted_return_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    works_return = "taxplan:admin" in ctx.scopes
    if not works_return:
        uploader = await return_uploader_uc_uid(db, extracted.id)
        works_return = uploader is not None and uploader == ctx.uc_uid
    if reveal == "full" and not works_return:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only the uploader of this return or a taxplan:admin may reveal full values",
        )
    if works_return and reveal == "full":
        await append_audit_event(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            event_type="extracted_return_pii_revealed",
            aggregate_type="extracted_return",
            aggregate_id=extracted.id,
            payload={
                "revealed_fields": pii_field_names(
                    extracted.extraction_raw or {},
                    [(field.field_key, field.value_text) for field in extracted.fields],
                )
            },
        )
        return extracted
    return masked_extracted_return_dict(extracted)


@router.patch("/extracted-fields/{field_id}", response_model=ExtractedFieldRead)
async def patch_field(
    field_id: UUID,
    payload: CorrectFieldRequest,
    _ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> ExtractedFieldRead:
    """Correct one extracted line. B-2 (review 4621): the echoed row goes
    through the shared sanitizer - with ``value_text`` omitted the stored text
    was previously returned verbatim, so ANY advisor could read the raw
    ``value_text`` of a PII-class field (e.g. an ``ssn`` row) by PATCHing the
    correction it already had. The full text is served only by the detail
    route's audited ``reveal=full`` path; the correction numbers are untouched."""
    try:
        field = await correct_field(db, field_id=field_id, payload=payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    field_read = ExtractedFieldRead.model_validate(field)
    field_read.value_text = sanitize_field_text(field_read.field_key, field_read.value_text)
    return field_read


@router.post(
    "/extracted-returns/{extracted_return_id}/confirm",
    response_model=ConfirmReturnResponse,
)
async def post_confirm_return(
    extracted_return_id: UUID,
    payload: ConfirmReturnRequest | None = None,
    ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
    db: AsyncSession = Depends(get_tenant_db),
) -> ConfirmReturnResponse:
    try:
        snapshot = await confirm_return(
            db,
            workspace_id=ctx.workspace_id,
            actor_uc_uid=ctx.uc_uid,
            extracted_return_id=extracted_return_id,
            compute_anyway=bool(payload and payload.compute_anyway),
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return ConfirmReturnResponse(
        extracted_return_id=extracted_return_id,
        snapshot_id=snapshot.id,
        total_tax_cents=snapshot.total_tax_cents,
        effective_rate=str(snapshot.effective_rate),
    )
