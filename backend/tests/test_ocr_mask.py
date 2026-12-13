"""TPO-OCR-MASK-1 (CLOP-1210A-144): SSN/TIN in extracted returns + documents.

Every advisor of a workspace could read every client's raw OCR (the 1040
SSN/TIN boxes live in ``extraction_raw``) from the list route, the detail
route, and the Accounting-Ops source-document manifest. Now:

  * the LIST route serves ``ExtractedReturnListItem`` - no ``extraction_raw``
    at all, for any role (part A);
  * the DETAIL route serves ``extraction_raw`` fully masked (last 4 only) to
    everyone, and the full values ONLY to a role that works the return
    (``taxplan:admin`` or the uploader of that return, read from the
    ``return_document_uploaded`` audit row) with ``reveal=full``, writing one
    audit row with the revealed field NAMES and never the values (part B);
  * the tax-documents manifest masks TIN/EIN/SSN-class and bank
    account/routing-class keys with the same helper before serving (part C).

DB-less route harness, same template as tests/helpers/upload_harness.py: the
production app and production handlers run with only the outer boundaries
replaced (auth verifier, tenant DB, audit writer). No network, no Postgres.
All fixture identifiers are fictional (900-00-1234 is an ITIN-range test
value); fixed UUIDs keep the "no 9-digit run anywhere in the JSON" assertions
deterministic.
"""
from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from app.main import create_app
from app.models.client import Client
from app.models.tax_year import ClientTaxYear, ExtractedField, ExtractedReturn
from tests.helpers.upload_harness import env

WS = "00000000-0000-0000-0000-000000000001"
# Fixed ids: no UUID hex that happens to start with 9 digits (would trip the
# "no unmasked 9-digit run" scans flakily).
RET_ID = UUID("f1f1f1f1-f1f1-4f1f-8f1f-f1f1f1f1f1f1")
CTY_ID = UUID("e2e2e2e2-e2e2-4e2e-8e2e-e2e2e2e2e2e2")
CLIENT_ID = UUID("d3d3d3d3-d3d3-4d3d-8d3d-d3d3d3d3d3d3")
FIELD_ID = UUID("c4c4c4c4-c4c4-4c4c-8c4c-c4c4c4c4c4c4")

FAKE_SSN = "900-00-1234"  # ITIN range, fictional
FAKE_SSN_BARE = "900001234"
FAKE_EIN = "90-1234567"
FAKE_ROUTING = "071000288"  # fictional
FAKE_ACCOUNT = "12345678901234"

NINE_DIGIT_RUN = re.compile(r"\b\d{3}-?\d{2}-?\d{4}\b|\b\d{2}-?\d{7}\b|\b\d{9}\b")

ROLE_TOKENS: dict[str, dict[str, Any]] = {
    "uploader": {"scope": "taxplan:advisor", "uc_uid": "uc-uploader"},
    "other-advisor": {"scope": "taxplan:advisor", "uc_uid": "uc-second-advisor"},
    "admin": {"scope": "taxplan:advisor taxplan:admin", "uc_uid": "uc-admin"},
    "viewer": {"scope": "taxplan:viewer", "uc_uid": "uc-viewer"},
}


def auth(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {role}", "X-Workspace-Id": WS}


def make_extracted() -> ExtractedReturn:
    """A return whose raw OCR carries fictional SSN/TIN/EIN values in the
    shapes the real 1040 extractor produces (dotted keys, nested dicts, and a
    free-text run containing an EIN)."""
    extracted = ExtractedReturn(
        id=RET_ID,
        workspace_id=UUID(WS),
        client_tax_year_id=CTY_ID,
        source_blob_key="fictional/blob.pdf",
        form_type="1040",
        extraction_status="needs_review",
        overall_confidence=0.9,
        extraction_raw={
            "profile": "form-1040-v1",
            "ssn": FAKE_SSN,
            "taxpayer": {"name": "Fictiona L. Person", "tin": FAKE_SSN_BARE},
            "payer_ein": FAKE_EIN,
            "notes": f"see attachment {FAKE_EIN} for payer details",
            "page_errors": [2],
            "fields": [
                {"field_key": "f1040.line1z_wages", "value_cents": 5000000},
            ],
        },
    )
    wages = ExtractedField(
        id=FIELD_ID,
        extracted_return_id=RET_ID,
        field_key="f1040.line1z_wages",
        value_cents=5000000,
        confidence=0.9,
        status="auto",
        bbox=None,
    )
    ssn_field = ExtractedField(
        id=UUID("b5b5b5b5-b5b5-4b5b-8b5b-b5b5b5b5b5b5"),
        extracted_return_id=RET_ID,
        field_key="ssn",
        value_text=FAKE_SSN,
        confidence=0.8,
        status="auto",
        bbox=None,
    )
    extracted.fields = [ssn_field, wages]
    return extracted


class FakeDb:
    """Answers ONLY the reads the three routes issue in these tests: the
    list route's ``scalars`` and the uploader lookup's ``scalar`` (the detail
    service call and the audit write are stubbed at the route module), and
    ``get`` for the manifest route's tax-year / client loads."""

    def __init__(
        self,
        *,
        returns: list[ExtractedReturn],
        uploader_uc_uid: str | None,
        tax_year: ClientTaxYear | None = None,
        client: Client | None = None,
        field: ExtractedField | None = None,
    ) -> None:
        self._returns = returns
        self._uploader = uploader_uc_uid
        self._tax_year = tax_year
        self._client = client
        self._field = field

    async def flush(self) -> None:
        return None

    async def scalars(self, _stmt: Any) -> Any:
        rows = self._returns

        class _Result:
            def all(self) -> list[ExtractedReturn]:
                return rows

        return _Result()

    async def scalar(self, _stmt: Any) -> Any:
        return self._uploader

    async def get(self, model: Any, _pk: Any) -> Any:
        if model is ClientTaxYear:
            return self._tax_year
        if model is Client:
            return self._client
        if model is ExtractedField:
            return self._field
        return None


def build_app(
    monkeypatch: Any,
    *,
    extracted: ExtractedReturn | None = None,
    uploader_uc_uid: str | None = "uc-uploader",
    tax_year: ClientTaxYear | None = None,
    client: Client | None = None,
    field: ExtractedField | None = None,
) -> tuple[TestClient, list[dict[str, Any]]]:
    """Production app; overridden: auth verifier (role-faking claims), tenant
    DB (FakeDb), detail-service load and the audit writer (recorded)."""
    import app.api.clients as clients_api
    import app.api.returns as returns_api
    import app.core.auth as authmod
    from app.integrations.keycloak import KeycloakVerifier

    env(monkeypatch)

    async def fake_verify(self: KeycloakVerifier, token: str) -> dict[str, Any]:
        role = ROLE_TOKENS[token]
        return {
            "sub": role["uc_uid"],
            "uc_uid": role["uc_uid"],
            "workspace_id": WS,
            "scope": role["scope"],
            "iss": "standalone",
        }

    async def _not_removed(*_args: object) -> bool:
        return False

    monkeypatch.setattr(KeycloakVerifier, "verify", fake_verify)
    monkeypatch.setattr(authmod, "membership_is_removed", _not_removed)

    returns = [extracted] if extracted is not None else []
    db = FakeDb(
        returns=returns,
        uploader_uc_uid=uploader_uc_uid,
        tax_year=tax_year,
        client=client,
        field=field,
    )

    async def _tenant_db() -> Any:
        yield db

    audit_calls: list[dict[str, Any]] = []

    async def _fake_get_extracted_return(_db: Any, _rid: Any) -> ExtractedReturn:
        if extracted is None:
            raise LookupError("extracted return not found")
        return extracted

    async def _record_audit(_db: Any, **kwargs: Any) -> None:
        audit_calls.append(kwargs)

    monkeypatch.setattr(returns_api, "get_extracted_return", _fake_get_extracted_return)
    monkeypatch.setattr(returns_api, "append_audit_event", _record_audit, raising=False)

    app = create_app()
    app.dependency_overrides[returns_api.get_tenant_db] = _tenant_db
    app.dependency_overrides[clients_api.get_tenant_db] = _tenant_db
    return TestClient(app, raise_server_exceptions=False), audit_calls


# ---------------------------------------------------------------------------
# (1) LIST route: no extraction_raw key in any item, for any role.
# ---------------------------------------------------------------------------


def test_list_route_serves_no_extraction_raw_for_any_role(monkeypatch: Any) -> None:
    client_, _audits = build_app(monkeypatch, extracted=make_extracted())
    for role in ("uploader", "other-advisor", "admin"):
        resp = client_.get(f"/api/v1/extracted-returns?client_id={CLIENT_ID}", headers=auth(role))
        assert resp.status_code == 200, (role, resp.text)
        items = resp.json()
        assert items, role
        for item in items:
            assert "extraction_raw" not in item, f"{role}: list item leaked OCR"
            # every other field the review screens read survives
            assert {"id", "client_tax_year_id", "form_type", "extraction_status"} <= set(item)
            assert item["fields"]
        assert FAKE_SSN not in resp.text, f"{role}: raw SSN present in list JSON"
    # the lowest caller (below advisor) never gets data at all on this route
    resp = client_.get(f"/api/v1/extracted-returns?client_id={CLIENT_ID}", headers=auth("viewer"))
    assert resp.status_code == 403


def test_list_route_exposes_reason_and_page_errors_without_raw(monkeypatch: Any) -> None:
    """A-1 (review 4621): the review screen's ExtractionIssueBanner reads the
    OCR reason and failed page numbers from the LIST item. Those two NON-PII
    diagnostics are their own fields now; the raw payload stays off the list."""
    extracted = make_extracted()
    extracted.extraction_status = "partial"
    extracted.extraction_raw = {
        **extracted.extraction_raw,
        "reason": "page 2 unreadable",
        "page_errors": [2, 5],
    }
    client_, _audits = build_app(monkeypatch, extracted=extracted)
    resp = client_.get(f"/api/v1/extracted-returns?client_id={CLIENT_ID}", headers=auth("uploader"))
    assert resp.status_code == 200, resp.text
    item = resp.json()[0]
    assert "extraction_raw" not in item, "list item still carries the raw OCR"
    assert item["extraction_reason"] == "page 2 unreadable"
    assert item["extraction_page_errors"] == [2, 5]


# ---------------------------------------------------------------------------
# (2) DETAIL route as a SECOND advisor (not uploader, not admin): no raw text,
#     no unmasked 9-digit value anywhere in the JSON.
# ---------------------------------------------------------------------------


def test_detail_route_second_advisor_sees_only_masked_values(monkeypatch: Any) -> None:
    client_, audits = build_app(monkeypatch, extracted=make_extracted())
    resp = client_.get(f"/api/v1/extracted-returns/{RET_ID}", headers=auth("other-advisor"))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # extraction_raw is PRESENT but fully masked (the review UI still gets its
    # reason/page_errors shape), and nothing in the payload carries a bare
    # 9-digit SSN/EIN run.
    assert "extraction_raw" in body
    assert body["extraction_raw"]["ssn"] == "***-**-1234"
    assert body["extraction_raw"]["taxpayer"]["tin"] == "***-**-1234"
    assert body["extraction_raw"]["payer_ein"] == "**-***4567"
    assert FAKE_SSN not in resp.text
    assert FAKE_SSN_BARE not in resp.text
    assert FAKE_EIN not in resp.text
    assert not NINE_DIGIT_RUN.search(resp.text), "unmasked 9-digit value in detail JSON"
    ssn_field = next(f for f in body["fields"] if f["field_key"] == "ssn")
    assert ssn_field["value_text"] == "***-**-1234"
    # B-4 (review 4621): a caller who does NOT work the return asking for
    # reveal=full is refused (403), not silently downgraded to the mask -
    # and the refused request reveals nothing, so no audit row is written.
    resp_full = client_.get(
        f"/api/v1/extracted-returns/{RET_ID}?reveal=full", headers=auth("other-advisor")
    )
    assert resp_full.status_code == 403, resp_full.text
    assert FAKE_SSN not in resp_full.text
    assert not NINE_DIGIT_RUN.search(resp_full.text)
    assert audits == []


# ---------------------------------------------------------------------------
# (3) DETAIL route as the lowest caller: the route refuses below advisor.
# ---------------------------------------------------------------------------


def test_detail_route_refuses_below_advisor(monkeypatch: Any) -> None:
    client_, _audits = build_app(monkeypatch, extracted=make_extracted())
    resp = client_.get(f"/api/v1/extracted-returns/{RET_ID}", headers=auth("viewer"))
    assert resp.status_code == 403
    assert resp.json()["detail"] == "insufficient scope"
    resp_full = client_.get(f"/api/v1/extracted-returns/{RET_ID}?reveal=full", headers=auth("viewer"))
    assert resp_full.status_code == 403


# ---------------------------------------------------------------------------
# (4) DETAIL as the role that works the return (uploader / admin): masked by
#     default; reveal=full gives the full values AND exactly one audit row
#     with the field NAMES and no value.
# ---------------------------------------------------------------------------


def test_detail_route_uploader_masked_by_default(monkeypatch: Any) -> None:
    client_, audits = build_app(monkeypatch, extracted=make_extracted())
    resp = client_.get(f"/api/v1/extracted-returns/{RET_ID}", headers=auth("uploader"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["extraction_raw"]["ssn"] == "***-**-1234"
    assert FAKE_SSN not in resp.text
    assert audits == []


def test_detail_route_uploader_reveal_full_writes_one_audit(monkeypatch: Any) -> None:
    client_, audits = build_app(monkeypatch, extracted=make_extracted())
    resp = client_.get(
        f"/api/v1/extracted-returns/{RET_ID}?reveal=full", headers=auth("uploader")
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["extraction_raw"]["ssn"] == FAKE_SSN
    assert body["extraction_raw"]["payer_ein"] == FAKE_EIN
    assert len(audits) == 1
    call = audits[0]
    assert call["event_type"] == "extracted_return_pii_revealed"
    assert call["actor_uc_uid"] == "uc-uploader"
    assert call["aggregate_type"] == "extracted_return"
    assert call["aggregate_id"] == RET_ID
    revealed = call["payload"]["revealed_fields"]
    assert "ssn" in revealed
    assert "taxpayer.tin" in revealed
    assert "payer_ein" in revealed
    assert "notes" in revealed  # the free-text run carrying the EIN
    # the audit row names fields and NEVER a value
    import json

    assert FAKE_SSN not in json.dumps(call["payload"])
    assert FAKE_SSN_BARE not in json.dumps(call["payload"])
    assert FAKE_EIN not in json.dumps(call["payload"])


def test_detail_route_admin_reveal_full_even_without_upload_event(monkeypatch: Any) -> None:
    # admin is not the uploader (no upload event at all) and still works the return
    client_, audits = build_app(
        monkeypatch, extracted=make_extracted(), uploader_uc_uid=None
    )
    resp = client_.get(f"/api/v1/extracted-returns/{RET_ID}?reveal=full", headers=auth("admin"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["extraction_raw"]["ssn"] == FAKE_SSN
    assert len(audits) == 1
    assert audits[0]["actor_uc_uid"] == "uc-admin"
    # and the same admin read WITHOUT the flag stays masked, writes no audit
    resp_masked = client_.get(f"/api/v1/extracted-returns/{RET_ID}", headers=auth("admin"))
    assert resp_masked.json()["extraction_raw"]["ssn"] == "***-**-1234"
    assert len(audits) == 1


# ---------------------------------------------------------------------------
# (5) tax-documents manifest: TIN/EIN/SSN-class AND bank account/routing-class
#     keys masked to the last 4; the stored manifest keeps the raw values.
# ---------------------------------------------------------------------------


def make_manifest_year() -> ClientTaxYear:
    docs = [
        {
            "id": "ao-doc-1",
            "doc_type": "1099-R",
            "tax_year": 2025,
            "payer_name": "Fictional Benefits Inc",
            "fields": {
                "recipient_tin": FAKE_SSN,
                "payer_ein": FAKE_EIN,
                "account_number": FAKE_ACCOUNT,
                "routing_number": FAKE_ROUTING,
                "taxable_amount": "5000",
                "gross_distributions": "UNKNOWN",
                # C-1 (review 4621): AO transcribes the form's labeled boxes
                # verbatim, so key style is not under TPO's control - camel
                # keys must mask, money boxes must NOT.
                "recipientTIN": "abc90000",
                "payerTin": 901234567,
                "reinvested_dividends": "1500",
                "social_security_benefits": "24000.00",
            },
        }
    ]
    return ClientTaxYear(
        id=CTY_ID,
        workspace_id=UUID(WS),
        client_id=CLIENT_ID,
        tax_year=2025,
        role="base",
        filing_status="single",
        source_documents=docs,
    )


def make_client() -> Client:
    return Client(
        id=CLIENT_ID,
        workspace_id=UUID(WS),
        display_name="Fictional Client",
        filing_status_default="single",
        status="active",
    )


def test_tax_documents_manifest_masks_tin_and_bank_values(monkeypatch: Any) -> None:
    cty = make_manifest_year()
    client_, _audits = build_app(
        monkeypatch, extracted=None, tax_year=cty, client=make_client()
    )
    resp = client_.get(f"/api/v1/clients/tax-years/{CTY_ID}/tax-documents", headers=auth("other-advisor"))
    assert resp.status_code == 200, resp.text
    fields = resp.json()["documents"][0]["fields"]
    assert fields["recipient_tin"] == "***-**-1234"
    assert fields["payer_ein"] == "**-***4567"
    assert fields["routing_number"] == "***-**-0288"
    assert fields["account_number"] == f"***-**-{FAKE_ACCOUNT[-4:]}"
    # non-PII values and structure survive
    assert fields["taxable_amount"] == "5000"
    assert fields["gross_distributions"] == "UNKNOWN"
    # C-1: camelCase TIN/EIN keys mask; "ein"/"social" SUBSTRING false
    # positives must show the real money figures, not last-4 masks.
    assert fields["recipientTIN"] == "***-**-0000"
    assert fields["payerTin"] == "***-**-4567"
    assert fields["reinvested_dividends"] == "1500"
    assert fields["social_security_benefits"] == "24000.00"
    assert resp.json()["documents"][0]["doc_type"] == "1099-R"
    assert FAKE_SSN not in resp.text
    assert FAKE_ROUTING not in resp.text
    assert FAKE_ACCOUNT not in resp.text
    assert not NINE_DIGIT_RUN.search(resp.text), "unmasked 9-digit value in manifest JSON"
    # nothing stored changed: the manifest on the row keeps the synced values
    assert cty.source_documents[0]["fields"]["recipient_tin"] == FAKE_SSN
    assert cty.source_documents[0]["fields"]["routing_number"] == FAKE_ROUTING


# ---------------------------------------------------------------------------
# B-1 (review 4621): every shape the reviewer listed comes back masked.
# ---------------------------------------------------------------------------


def test_b1_masker_catches_every_review_shape() -> None:
    from app.services.pii_mask import mask_json, mask_text, pii_field_names, sanitize_field_text

    # separator variants and runs glued to letters / underscores
    assert mask_text("SSN 900 00 1234 on line") == "SSN ***-**-1234 on line"
    assert mask_text("900.00.1234") == "***-**-1234"
    assert mask_text("900\u201300\u20131234") == "***-**-1234"  # en dash
    assert mask_text("900\u201400\u20141234") == "***-**-1234"  # em dash
    assert mask_text("SSN900001234") == "SSN***-**-1234"
    assert mask_text("id_900001234") == "id_***-**-1234"
    # 9-digit int / float JSON values under a NON-PII key
    assert mask_json({"recipient_id": 900001234}) == {"recipient_id": "***-**-1234"}
    assert mask_json({"amount": 900001234.0}) == {"amount": "***-**-1234"}
    # a PII-class key holding a CONTAINER: the PII verdict reaches every leaf
    assert mask_json({"ssn": {"value": "900 00 1234"}}) == {"ssn": {"value": "***-**-1234"}}
    assert mask_json({"ssn": [900001234]}) == {"ssn": ["***-**-1234"]}
    assert mask_json({"ssn": {"note": "abcdef12345678"}}) == {"ssn": {"note": "***-**-5678"}}
    # label/value OCR pairs (1040 box transcription)
    pair = mask_json([{"label": "Your social security number", "value": "900 00 1234"}])
    assert pair[0]["value"] == "***-**-1234"
    # canonical (non-PII-key) field text carrying a space-separated SSN
    assert sanitize_field_text("f1040.line1z_wages", "900 00 1234") == "***-**-1234"
    # the reveal audit row names the PII key even when it holds a container
    assert "ssn" in pii_field_names({"ssn": [900001234]})
    assert "ssn" in pii_field_names({"ssn": {"value": "900 00 1234"}})
    # nothing masked above still carries the first five digits of the fake SSN
    for out in (
        mask_text("SSN 900 00 1234 on line"),
        mask_json({"recipient_id": 900001234, "tin": "900.00.1234"}),
    ):
        assert "90000" not in str(out)


def test_n1_ocr_separator_variants_are_shape_masked() -> None:
    from app.services.pii_mask import mask_json, mask_text, sanitize_field_text

    ssn_shapes = (
        "900  00  1234",
        "900 - 00 - 1234",
        "900/00/1234",
        "900\u201000\u20101234",
        "900\u201100\u20111234",
        "900\u221200\u22121234",
    )
    for shape in ssn_shapes:
        assert mask_text(shape) == "***-**-1234"
        assert sanitize_field_text("notes", shape) == "***-**-1234"
        assert mask_json({"notes": shape}) == {"notes": "***-**-1234"}
    assert mask_text("12 - 3456789") == "**-***6789"
    assert mask_json([{"label": "Your social security number", "value": ssn_shapes[0]}]) == [
        {"label": "Your social security number", "value": "***-**-1234"}
    ]


# ---------------------------------------------------------------------------
# B-2 (review 4621): PATCH /extracted-fields must not echo raw PII value_text.
# ---------------------------------------------------------------------------


def test_patch_field_does_not_echo_raw_pii_text(monkeypatch: Any) -> None:
    ssn_field = ExtractedField(
        id=FIELD_ID,
        extracted_return_id=RET_ID,
        field_key="ssn",
        value_text=FAKE_SSN,
        confidence=0.8,
        status="auto",
        bbox=None,
    )
    client_, _audits = build_app(monkeypatch, extracted=None, field=ssn_field)
    resp = client_.patch(
        f"/api/v1/extracted-fields/{FIELD_ID}",
        json={"corrected_value_cents": 42},
        headers=auth("other-advisor"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["corrected_value_cents"] == 42  # the correction itself survives
    assert body["value_text"] == "***-**-1234", "PATCH echoed the raw PII text"
    assert FAKE_SSN not in resp.text


# ---------------------------------------------------------------------------
# B-2/B-3 (review 4621): PATCH /extracted-fields and the upload route must not
# echo raw OCR text - masked by default everywhere, full values only via the
# detail route's audited reveal=full.
# ---------------------------------------------------------------------------


def test_upload_response_is_masked(monkeypatch: Any) -> None:
    from tests.helpers import upload_harness as uh

    ocr = {
        "fields": [
            {"field_key": "ssn", "value_text": FAKE_SSN, "confidence": 0.9},
            {
                "field_key": "f1040.line1z_wages",
                "value_cents": 5000000,
                "value_text": "5000000",
                "confidence": 0.99,
            },
        ],
        "overall_confidence": 0.9,
        "ssn": FAKE_SSN,
        "payer_ein": FAKE_EIN,
    }
    client_ = uh.build_client(monkeypatch, ocr)
    resp = client_.post(
        uh.upload_path(),
        files={"file": ("ret.pdf", b"%PDF-1.4 fictional body", "application/pdf")},
        headers=uh.AUTH,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    # the uploader passes the role rule, but WITHOUT reveal=full even their
    # upload response carries masked values only (no unaudited reveal)
    assert body["extraction_raw"]["ssn"] == "***-**-1234"
    assert body["extraction_raw"]["payer_ein"] == "**-***4567"
    ssn_field = next(f for f in body["fields"] if f["field_key"] == "ssn")
    assert ssn_field["value_text"] == "***-**-1234"
    assert FAKE_SSN not in resp.text
    assert FAKE_EIN not in resp.text
    assert not NINE_DIGIT_RUN.search(resp.text), "unmasked 9-digit value in upload JSON"


def test_n4_upload_response_includes_failure_banner_diagnostics(monkeypatch: Any) -> None:
    from tests.helpers import upload_harness as uh

    client_ = uh.build_client(
        monkeypatch,
        {
            "fields": [],
            "degraded": True,
            "reason": "page 2 unreadable",
            "page_errors": [2, 5],
            "overall_confidence": 0.0,
        },
    )
    resp = client_.post(
        uh.upload_path(),
        files={"file": ("ret.pdf", b"%PDF-1.4 fictional body", "application/pdf")},
        headers=uh.AUTH,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["extraction_status"] == "failed"
    assert resp.json()["extraction_reason"] == "page 2 unreadable"
    assert resp.json()["extraction_page_errors"] == [2, 5]


def test_n6_page_errors_exclude_boolean_values(monkeypatch: Any) -> None:
    from app.services.extraction import masked_extracted_return_dict

    extracted = make_extracted()
    extracted.extraction_raw = {**extracted.extraction_raw, "page_errors": [True, 2, False, 5]}
    client_, _audits = build_app(monkeypatch, extracted=extracted)
    resp = client_.get(f"/api/v1/extracted-returns?client_id={CLIENT_ID}", headers=auth("uploader"))
    assert resp.status_code == 200, resp.text
    assert resp.json()[0]["extraction_page_errors"] == [2, 5]
    assert masked_extracted_return_dict(extracted)["extraction_page_errors"] == [2, 5]


def test_c1_key_matching_is_token_aware_and_camel_case_safe() -> None:
    from app.services.pii_mask import is_bank_key, is_pii_key

    for key in (
        "ssn", "SSN", "tin", "TIN", "recipient_tin", "recipientTIN",
        "RecipientTIN", "payerTin", "ein", "fein", "payer_ein", "taxpayer_id",
        "social_security_number", "socialSecurityNumber", "taxId", "tax_id",
    ):
        assert is_pii_key(key), key
    for key in (
        "reinvested_dividends",  # contains "ein" but no ein TOKEN
        "social_security_benefits",  # SSA-1099 money box, not an SSN box
        "social_security_taxable",
        "routing_number", "tiny_box", "printing", "continent", "painting",
        "acquirer", "tax_year", "taxable_amount",
    ):
        assert not is_pii_key(key), key
    for key in ("account_number", "routing_number", "aba_routing", "acct_no", "bankAccount"):
        assert is_bank_key(key), key
    assert not is_bank_key("discount")


def test_n2_glued_and_variant_identity_keys_are_masked() -> None:
    from app.services.pii_mask import is_pii_key, mask_json

    identity_keys = (
        "spousessn", "payerssn", "recipientssn", "ssns", "SSN4", "EINs",
        "socialSecurity", "itin", "ITIN", "atin", "employer_identification_number",
    )
    for key in identity_keys:
        assert is_pii_key(key), key
        assert mask_json({key: "abc90000"}) == {key: "***-**-0000"}
    for money_key in ("reinvested_dividends", "social_security_benefits"):
        assert not is_pii_key(money_key)
        assert mask_json({money_key: "24000.00"}) == {money_key: "24000.00"}


def test_n3_leading_zero_json_number_is_masked() -> None:
    from app.services.pii_mask import mask_json

    # 099-00-0000 is invalid by its 00 group; a JSON number loses the first 0.
    assert mask_json({"recipient_id": 99000000}) == {"recipient_id": "***-**-0000"}
