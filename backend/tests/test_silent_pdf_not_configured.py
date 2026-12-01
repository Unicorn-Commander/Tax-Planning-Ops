"""TPO-SILENT-9: a plan PDF must not be a JSON blob stored as
application/pdf when there is no PDF service.

With PDF_SERVICE_URL empty and TPO_ALLOW_NO_STORAGE false (the default),
render() raises PdfServiceNotConfiguredError and the plan-PDF route answers
503 "PDF service is not configured" BEFORE any PlanDocument row or audit
event is written (the service raises before it inserts the row). With the
dev opt-out true, the old JSON-stub behaviour is kept: the service runs the
full path (render -> store -> PlanDocument row -> audit event).

Runs the PRODUCTION plan-PDF route + service with the database and storage
stubbed at the boundary: no network, no Postgres. The PDF service boundary
is the REAL render (no stub), which is the thing under test.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

import app.api.pdf as pdf_api
import app.core.config as config_mod
import app.services.pdf as pdf_service
from app.integrations.pdf_service import (
    PdfServiceNotConfiguredError,
    render,
)
from app.models.client import Client
from app.models.tax_year import (
    ClientTaxYear,
    PlanDocument,
    TaxSituationSnapshot,
)
from tests.helpers.upload_harness import AUTH, env

WS = UUID("00000000-0000-0000-0000-000000000001")
PLAN_YEAR_ID = UUID("11111111-1111-1111-1111-111111111111")


def _settings(allow: bool) -> Any:
    # Garage is configured (fictional keys) so the failure under test is the
    # PDF service, not storage; the PDF service has no URL.
    return config_mod.Settings(
        _env_file=None,
        PDF_SERVICE_URL="",
        TPO_ALLOW_NO_STORAGE=allow,
        GARAGE_ACCESS_KEY="fictional-access-key",
        GARAGE_SECRET_KEY="fictional-secret-key",  # noqa: S106 - test fixture
    )


async def test_render_raises_without_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty PDF_SERVICE_URL + flag false: render raises the typed error
    instead of returning JSON bytes that would be stored as application/pdf."""
    monkeypatch.setenv("TPO_ALLOW_NO_STORAGE", "false")
    with pytest.raises(PdfServiceNotConfiguredError):
        await render({"firm_name": "fictional"}, _settings(False))


async def test_render_keeps_json_stub_when_flag_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty PDF_SERVICE_URL + flag true: the old JSON-stub bytes come back."""
    monkeypatch.setenv("TPO_ALLOW_NO_STORAGE", "true")
    out = await render({"firm_name": "fictional"}, _settings(True))
    assert b"fictional" in out


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class PdfFakeSession:
    """Just enough of AsyncSession for generate_plan_pdf's reads/writes.

    Dispatches on the table name the statement renders: the snapshot query
    must answer the one row the service needs, the parent-row lock and the
    strategies/quarterlies queries answer empty (a plan with no strategies
    or estimated payments is a valid input)."""

    def __init__(self) -> None:
        self.plan_year = ClientTaxYear(
            id=PLAN_YEAR_ID,
            workspace_id=WS,
            client_id=UUID("22222222-2222-2222-2222-222222222222"),
            tax_year=2025,
            role="owner",
            filing_status="single",
        )
        self.client = Client(
            id=self.plan_year.client_id,
            workspace_id=WS,
            display_name="Fictional Client",
        )
        self.snapshot = TaxSituationSnapshot(
            id=UUID("33333333-3333-3333-3333-333333333333"),
            workspace_id=WS,
            client_tax_year_id=self.plan_year.id,
            inputs={
                "filing_status": "single",
                "wages_cents": 100_000_00,
            },
            assumptions={},
            bracket_set_id=UUID("44444444-4444-4444-4444-444444444444"),
            total_income_cents=100_000_00,
            agi_cents=100_000_00,
            taxable_income_cents=90_000_00,
            total_tax_cents=10_000_00,
            marginal_rate=0.22,
            effective_rate=0.10,
            has_manual_override=False,
        )
        self._added: list[Any] = []

    def add(self, obj: Any) -> None:
        self._added.append(obj)

    async def get(self, model: Any, pk: Any) -> Any:
        if model is ClientTaxYear:
            return self.plan_year
        if model is Client:
            return self.client
        return None

    async def execute(self, stmt: Any, *_params: Any) -> _Result:
        # str(select(...)) renders the table name (not the Python model).
        text = str(stmt)
        if "tax_situation_snapshot" in text:
            return _Result([self.snapshot])
        return _Result([])

    async def scalar(self, _stmt: Any, *_params: Any) -> Any:
        # No PlanDocument rows yet (max(version) -> NULL -> version 1); no
        # audit head either (the audit write is stubbed in the route tests).
        return None

    async def flush(self) -> None:
        for obj in self._added:
            if getattr(obj, "id", None) is None:
                obj.id = UUID("55555555-5555-5555-5555-555555555555")


def _build_client(monkeypatch: pytest.MonkeyPatch, session: PdfFakeSession) -> Any:
    from fastapi.testclient import TestClient

    from app.main import create_app

    env(monkeypatch)
    added: list[Any] = []
    audit_calls: list[Any] = []

    # env() clears the Garage keys; this test exercises the REAL put_object
    # (storage is configured, the PDF service is the thing under test), so
    # point it at a localhost endpoint that refuses the connection: a
    # connection error cannot fake a store.
    monkeypatch.setenv("GARAGE_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("GARAGE_ACCESS_KEY", "fictional-access-key")
    monkeypatch.setenv("GARAGE_SECRET_KEY", "fictional-secret-key")

    async def _fake_append_audit(*_args: Any, **_kwargs: Any) -> None:
        audit_calls.append(_kwargs)

    async def _recording_put_object(**kwargs: Any) -> Any:
        from app.integrations.garage import StoredBlob

        return StoredBlob(key="fictional/plan.pdf", encrypted=True)

    monkeypatch.setattr(pdf_service, "append_audit_event", _fake_append_audit)
    monkeypatch.setattr(pdf_service, "put_object", _recording_put_object)

    app = create_app()

    async def _override_tenant_db() -> Any:
        # The service adds rows to the session it is handed, so the override
        # hands out ONE session (and records its add() calls) per request.
        original_add = session.add

        def _record(obj: Any) -> None:
            added.append(obj)
            original_add(obj)

        session.add = _record
        yield session

    app.dependency_overrides[pdf_api.get_tenant_db] = _override_tenant_db
    app.dependency_overrides[config_mod.get_settings] = lambda: _settings(True)
    client = TestClient(app, raise_server_exceptions=False)
    return client, added, audit_calls


def test_plan_pdf_route_503_no_row_no_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty PDF_SERVICE_URL + flag false: the route answers 503 with the
    clear detail and writes NEITHER a PlanDocument row NOR an audit event.
    The render boundary here is the REAL render (no stub)."""
    session = PdfFakeSession()
    client, added, audit_calls = _build_client(monkeypatch, session)
    client.app.dependency_overrides[config_mod.get_settings] = lambda: _settings(False)

    resp = client.post(f"/api/v1/plans/{PLAN_YEAR_ID}/pdf", headers=AUTH)
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "PDF service is not configured"
    assert not [row for row in added if isinstance(row, PlanDocument)]
    assert audit_calls == []


def test_plan_pdf_route_old_behaviour_when_flag_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty PDF_SERVICE_URL + flag true: the old behaviour holds. The
    service runs the full path: the JSON stub is rendered, stored, the
    PlanDocument row is written and the audit event is appended. (Storage is
    a recording stub at the boundary, so no network; the render boundary is
    the REAL render, which must NOT raise the typed error when the flag is
    true.)"""
    session = PdfFakeSession()
    client, added, audit_calls = _build_client(monkeypatch, session)

    resp = client.post(f"/api/v1/plans/{PLAN_YEAR_ID}/pdf", headers=AUTH)
    assert resp.status_code == 200, resp.text
    docs = [row for row in added if isinstance(row, PlanDocument)]
    assert len(docs) == 1
    assert audit_calls and audit_calls[0]["event_type"] == "plan_pdf_generated"
