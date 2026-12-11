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
    ) -> None:
        self._returns = returns
        self._uploader = uploader_uc_uid
        self._tax_year = tax_year
        self._client = client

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
        return None


def build_app(
    monkeypatch: Any,
    *,
    extracted: ExtractedReturn | None = None,
    uploader_uc_uid: str | None = "uc-uploader",
    tax_year: ClientTaxYear | None = None,
    client: Client | None = None,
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
        returns=returns, uploader_uc_uid=uploader_uc_uid, tax_year=tax_year, client=client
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
