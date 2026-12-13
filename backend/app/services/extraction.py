from __future__ import annotations

import hashlib
import logging
from typing import Any
from uuid import UUID

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.engines.form1040 import Form1040Inputs, calculate_form1040
from app.integrations.garage import put_object
from app.integrations.ocr_qwenvl import extract_1040
from app.models.client import Client
from app.models.tax_year import (
    AuditJournal,
    ClientTaxYear,
    Document,
    ExtractedField,
    ExtractedReturn,
    TaxSituationSnapshot,
)
from app.schemas.extraction import ClientTaxYearCreate, CorrectFieldRequest
from app.services.audit import append_audit_event
from app.services.pii_mask import mask_json, sanitize_field_text
from app.services.tax_config import resolve_bracket_set, to_engine_config

logger = logging.getLogger("tax_planning_ops.extraction")

_UPLOAD_CHUNK_SIZE = 1024 * 1024


class UploadTooLargeError(ValueError):
    """The uploaded body exceeds MAX_UPLOAD_BYTES (413, not 422)."""


FIELD_TO_INPUT = {
    "f1040.line1z_wages": "wages_cents",
    "f1040.line2b_taxable_interest": "taxable_interest_cents",
    "f1040.line3a_qualified_div": "qualified_dividends_cents",
    "f1040.line3b_ordinary_div": "ordinary_dividends_cents",
    "f1040.line4b_ira_taxable": "ira_taxable_cents",
    "f1040.line5b_pensions_taxable": "pensions_taxable_cents",
    "f1040.line6b_ss_taxable": "social_security_taxable_cents",
    "f1040.line7_capital_gain": "capital_gain_loss_cents",
    "f1040.line8_sch1_income": "schedule_1_income_cents",
    "f1040.line10_adjustments": "adjustments_cents",
    "f1040.line12_deduction": "itemized_deduction_cents",
    "f1040.line13_qbi": "qbi_deduction_cents",
    "f1040.line25_withholding": "withholding_cents",
    "f1040.line26_est_payments": "estimated_payments_cents",
    "f1040.line11_agi": "reported_agi_cents",
    "f1040.line15_taxable_income": "reported_taxable_income_cents",
    "f1040.line24_total_tax": "reported_total_tax_cents",
}

# Every canonical 1040 line the review screen offers. Rows are pre-created on
# upload (status "missing") so the advisor can hand-key a return even when OCR
# is disabled or returned nothing for a line.
CANONICAL_1040_FIELD_KEYS = tuple(FIELD_TO_INPUT.keys())


async def create_tax_year(
    db: AsyncSession,
    workspace_id: UUID,
    payload: ClientTaxYearCreate,
) -> ClientTaxYear:
    # TPO-FK-1: a parent id from another workspace is refused (404) before the
    # child insert. Postgres FK checks bypass RLS, so a foreign client id would
    # otherwise be accepted.
    client = await db.get(Client, payload.client_id)
    if client is None:
        raise LookupError("client not found")

    tax_year = ClientTaxYear(workspace_id=workspace_id, **payload.model_dump())
    db.add(tax_year)
    await db.flush()
    await db.refresh(tax_year)
    return tax_year


async def upload_return_document(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    client_tax_year_id: UUID,
    upload: UploadFile,
    settings: Settings,
) -> ExtractedReturn:
    # TPO-FK-1: a parent id from another workspace is refused (404) before the
    # child insert. Postgres FK checks bypass RLS, so a foreign tax-year id
    # would otherwise be accepted.
    tax_year = await db.get(ClientTaxYear, client_tax_year_id)
    if tax_year is None:
        raise LookupError("tax year not found")

    # Read in chunks with a RUNNING cap: an oversize body without a usable
    # Content-Length is rejected at the first byte over the limit instead of
    # being fully buffered in memory first (TPO-UP-1).
    parts: list[bytes] = []
    size = 0
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        size += len(chunk)
        if size > settings.MAX_UPLOAD_BYTES:
            raise UploadTooLargeError(
                f"file exceeds {settings.MAX_UPLOAD_BYTES} bytes"
            )
        parts.append(chunk)
    blob = b"".join(parts)
    if not blob.startswith(b"%PDF"):
        raise ValueError("uploaded file is not a valid PDF (missing %PDF header)")
    digest = hashlib.sha256(blob).hexdigest()
    blob_key = f"{workspace_id}/{client_tax_year_id}/source/{digest}.pdf"
    # TPO-F90-BLOB: the blob is a PDF (validated above) — store it as
    # application/pdf unconditionally. Echoing the client's Content-Type
    # (or defaulting to it) let a caller tag a PDF as e.g. text/html, which
    # a browser honoring that metadata on download could render.
    stored = await put_object(
        key=blob_key,
        data=blob,
        content_type="application/pdf",
        settings=settings,
    )
    document = Document(
        workspace_id=workspace_id,
        client_tax_year_id=client_tax_year_id,
        kind="form_1040",
        source_blob_key=stored.key,
        original_filename=upload.filename or "return.pdf",
        content_hash=digest,
        status="ocr_running",
    )
    db.add(document)
    extracted = ExtractedReturn(
        workspace_id=workspace_id,
        client_tax_year_id=client_tax_year_id,
        source_blob_key=stored.key,
        form_type="1040",
        extraction_status="pending",
        extraction_raw={},
    )
    db.add(extracted)
    await db.flush()

    ocr_payload = await extract_1040(blob, settings)
    seen_keys: set[str] = set()
    if ocr_payload is None:
        # OCR disabled/not configured: hand-key path, the pre-existing case.
        document.status = "extracted"
        extracted.extraction_status = "needs_review"
        extracted.extraction_raw = {"degraded": True, "reason": "ocr disabled or unavailable"}
        extracted.overall_confidence = 0.0
    else:
        degraded = bool(ocr_payload.get("degraded"))
        page_errors = list(ocr_payload.get("page_errors") or [])
        if degraded and not ocr_payload.get("fields"):
            status_out = "failed"
        elif degraded or page_errors:
            status_out = "partial"
        else:
            status_out = "needs_review"
        document.status = status_out
        extracted.extraction_status = status_out
        extracted.ocr_job_id = str(ocr_payload.get("job_id") or "")
        extracted.overall_confidence = float(ocr_payload.get("overall_confidence", 0))
        extracted.extraction_raw = ocr_payload
        for field in ocr_payload.get("fields", []):
            key = str(field["field_key"])
            seen_keys.add(key)
            db.add(
                ExtractedField(
                    extracted_return_id=extracted.id,
                    field_key=key,
                    value_cents=field.get("value_cents"),
                    value_text=field.get("value_text"),
                    confidence=float(field.get("confidence", 0)),
                    status="auto",
                    bbox=field.get("bbox"),
                )
            )
        if status_out != "needs_review":
            logger.warning(
                "1040 upload %s for tax year %s: extraction %s%s",
                extracted.id,
                client_tax_year_id,
                status_out,
                f" (pages failed: {page_errors})" if page_errors else "",
            )
    # Pre-create every canonical line OCR did not return so the advisor can
    # review and hand-key the full return (the degraded path creates all rows).
    for key in CANONICAL_1040_FIELD_KEYS:
        if key in seen_keys:
            continue
        db.add(
            ExtractedField(
                extracted_return_id=extracted.id,
                field_key=key,
                value_cents=None,
                value_text=None,
                confidence=0.0,
                status="missing",
                bbox=None,
            )
        )
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="return_document_uploaded",
        aggregate_type="extracted_return",
        aggregate_id=extracted.id,
        payload={"blob_key": stored.key, "content_hash": digest, "encrypted": stored.encrypted},
    )
    await db.flush()
    return await get_extracted_return(db, extracted.id)


async def get_extracted_return(db: AsyncSession, extracted_return_id: UUID) -> ExtractedReturn:
    extracted = await db.scalar(
        select(ExtractedReturn)
        .options(selectinload(ExtractedReturn.fields))
        .where(ExtractedReturn.id == extracted_return_id)
    )
    if extracted is None:
        raise LookupError("extracted return not found")
    return extracted


async def return_uploader_uc_uid(db: AsyncSession, extracted_return_id: UUID) -> str | None:
    """TPO-OCR-MASK-1: the uc_uid of the advisor who uploaded this return, read
    from the ``return_document_uploaded`` audit row the upload wrote (the only
    per-return assignment the data model keeps - there is no preparer/assignee
    column on a return, tax year or engagement). RLS already scopes the journal
    to the caller's workspace. None when the return has no upload event (e.g.
    seeded data): then only an admin works it."""
    return await db.scalar(
        select(AuditJournal.actor_uc_uid)
        .where(
            AuditJournal.event_type == "return_document_uploaded",
            AuditJournal.aggregate_type == "extracted_return",
            AuditJournal.aggregate_id == extracted_return_id,
        )
        .order_by(AuditJournal.created_at.asc(), AuditJournal.id.asc())
        .limit(1)
    )


def masked_extracted_return_dict(extracted: ExtractedReturn) -> dict[str, Any]:
    """TPO-OCR-MASK-1: the detail-route payload with every SSN/TIN/EIN masked
    to the last 4 (``pii_mask`` is the single masker): the whole ``extraction_raw``
    JSON is masked at every depth, and ``ExtractedField.value_text`` is masked
    for PII-class field keys (and for any text carrying a 9-digit SSN/EIN
    shape). Returns a NEW dict - the ORM row is never mutated, so nothing an
    admin reveals can be un-masked into a stored value, and nothing stored
    changes. The returned dict is shaped exactly like ``ExtractedReturnRead``.
    """
    raw = extracted.extraction_raw or {}
    reason = raw.get("reason")
    return {
        "id": extracted.id,
        "client_tax_year_id": extracted.client_tax_year_id,
        "form_type": extracted.form_type,
        "extraction_status": extracted.extraction_status,
        "overall_confidence": extracted.overall_confidence,
        "extraction_raw": mask_json(raw),
        "extraction_reason": (
            sanitize_field_text("", reason) if isinstance(reason, str) else None
        ),
        "extraction_page_errors": [
            page for page in (raw.get("page_errors") or []) if isinstance(page, int)
        ],
        "fields": [
            {
                "id": field.id,
                "field_key": field.field_key,
                "value_cents": field.value_cents,
                "value_text": sanitize_field_text(field.field_key, field.value_text),
                "confidence": field.confidence,
                "status": field.status,
                "bbox": field.bbox,
                "corrected_value_cents": field.corrected_value_cents,
            }
            for field in extracted.fields
        ],
    }


async def correct_field(
    db: AsyncSession,
    *,
    field_id: UUID,
    payload: CorrectFieldRequest,
) -> ExtractedField:
    field = await db.get(ExtractedField, field_id)
    if field is None:
        raise LookupError("field not found")
    field.corrected_value_cents = payload.corrected_value_cents
    if payload.value_text is not None:
        field.value_text = payload.value_text
    if payload.corrected_value_cents is None:
        # Clearing an override is not an override — don't fabricate a manual flag.
        field.status = "auto" if field.value_cents is not None else "missing"
    else:
        field.status = "corrected"
    await db.flush()
    return field


def _inputs_from_fields(tax_year: ClientTaxYear, fields: list[ExtractedField]) -> Form1040Inputs:
    values: dict[str, Any] = {"filing_status": tax_year.filing_status}
    for field in fields:
        target = FIELD_TO_INPUT.get(field.field_key)
        if not target:
            continue
        value = (
            field.corrected_value_cents
            if field.corrected_value_cents is not None
            else field.value_cents
        )
        if value is None:
            # Unfilled canonical line (status "missing"): engine defaults apply.
            continue
        values[target] = value
    return Form1040Inputs(**values)


async def confirm_return(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    extracted_return_id: UUID,
    compute_anyway: bool = False,
) -> TaxSituationSnapshot:
    # TPO-TWICE-F4: lock the extracted return row BEFORE the replay check.
    # The check-then-act below (extraction_status + prior event) races two
    # concurrent confirms: both read the unconfirmed row and both write a
    # snapshot + a return_confirmed event. FOR UPDATE serializes them in the
    # same transaction; the loser waits on the row lock, then sees the
    # winner's committed state and takes the existing replay path.
    extracted = (
        await db.execute(
            select(ExtractedReturn)
            .options(selectinload(ExtractedReturn.fields))
            .where(ExtractedReturn.id == extracted_return_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if extracted is None:
        raise LookupError("extracted return not found")
    tax_year = await db.get(ClientTaxYear, extracted.client_tax_year_id)
    if tax_year is None:
        raise LookupError("tax year not found")
    # TPO-F92-CONFIRM: a replayed confirm (double-click, retried request) must
    # not write a second snapshot or a second audit event. The first confirm
    # stamped extraction_status="confirmed" and appended a "return_confirmed"
    # audit event for this aggregate — if both are present, this call is a
    # replay: return the snapshot the first confirm wrote. The guard reads
    # committed state, so it also survives a retry on a fresh session after
    # the first attempt committed.
    if extracted.extraction_status == "confirmed":
        previous_event = await db.scalar(
            select(AuditJournal)
            .where(
                AuditJournal.workspace_id == workspace_id,
                AuditJournal.event_type == "return_confirmed",
                AuditJournal.aggregate_type == "extracted_return",
                AuditJournal.aggregate_id == extracted.id,
            )
            .order_by(AuditJournal.created_at.desc(), AuditJournal.id.desc())
        )
        if previous_event is not None:
            snapshot_id = previous_event.payload.get("snapshot_id")
            if snapshot_id is not None:
                snapshot = await db.get(TaxSituationSnapshot, UUID(snapshot_id))
                if snapshot is not None:
                    return snapshot
    has_any_value = any(
        field.corrected_value_cents is not None or field.value_cents is not None
        for field in extracted.fields
    )
    if not has_any_value and not compute_anyway:
        raise ValueError(
            "no field values present on this return; review/correct fields first "
            "or pass compute_anyway=true to confirm an empty baseline"
        )
    bracket_set = await resolve_bracket_set(
        db,
        tax_year=tax_year.tax_year,
        filing_status=tax_year.filing_status,
    )
    if bracket_set is None:
        raise LookupError("tax bracket set not found")

    inputs = _inputs_from_fields(tax_year, extracted.fields)
    result = calculate_form1040(inputs, to_engine_config(bracket_set))
    extracted.extraction_status = "confirmed"
    extracted.confirmed_by = actor_uc_uid
    tax_year.is_locked = True
    for field in extracted.fields:
        if field.status == "auto":
            field.status = "confirmed"
    snapshot = TaxSituationSnapshot(
        workspace_id=workspace_id,
        client_tax_year_id=tax_year.id,
        inputs=inputs.model_dump(),
        assumptions={},
        bracket_set_id=bracket_set.id,
        total_income_cents=result.total_income_cents,
        agi_cents=result.agi_cents,
        taxable_income_cents=result.taxable_income_cents,
        total_tax_cents=result.total_tax_cents,
        marginal_rate=result.marginal_rate,
        effective_rate=result.effective_rate,
        has_manual_override=any(
            field.corrected_value_cents is not None for field in extracted.fields
        ),
    )
    db.add(snapshot)
    await db.flush()
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="return_confirmed",
        aggregate_type="extracted_return",
        aggregate_id=extracted.id,
        payload={
            "snapshot_id": str(snapshot.id),
            "total_tax_cents": result.total_tax_cents,
            "reconciliation": [item.model_dump() for item in result.reconciliation],
        },
    )
    await db.flush()
    return snapshot
