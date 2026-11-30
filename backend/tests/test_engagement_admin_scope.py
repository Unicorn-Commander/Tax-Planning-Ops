"""TPO-ADMIN-SCOPE: the /admin fee write requires taxplan:admin; the reads stay advisor.

GET /api/v1/admin/branding and GET /api/v1/admin/engagements/{client_id}/fee are
read by advisor-facing pages (memo/page.tsx and present/page.tsx), so they stay
at taxplan:advisor on purpose. Only the write, PUT
/api/v1/admin/engagements/{client_id}/fee, is guarded with the same admin scope
the other admin-guarded writes use (pattern copied from app/api/admin.py:28,
put_tax_bracket_set); no frontend caller PUTs it.

Tests drive the production app with only the tenant-DB dependency overridden
and the bearer verifier pinned to advisor-only vs admin claims: an advisor gets
200 on both GETs but 403 on the PUT; an admin gets 200 on the PUT. No database,
no network; all subjects and hosts are fictional.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core import auth as authmod
from app.core.config import get_settings
from app.integrations import keycloak as keycloak_mod
from app.main import create_app
from app.models.client import Client

WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}
CLIENT_ID = str(uuid4())

BRANDING_URL = "/api/v1/admin/branding"
FEE_URL = f"/api/v1/admin/engagements/{CLIENT_ID}/fee"


class FakeSession:
    """Answers the engagement service's scalar lookups by entity: the client
    row exists, every other lookup (branding, engagement) is 'no row yet'."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    async def scalar(self, stmt: Any, *_a: Any, **_k: Any) -> Any:
        if stmt.column_descriptions[0]["entity"] is Client:
            return Client(id=UUID(CLIENT_ID), workspace_id=UUID(WS),
                          display_name="Jordan Alvarez")
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

    async def refresh(self, obj: Any) -> None:
        obj.created_at = datetime.now(UTC)
        obj.updated_at = datetime.now(UTC)


def _app(monkeypatch: pytest.MonkeyPatch, *, admin: bool) -> TestClient:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    get_settings.cache_clear()

    async def not_removed(*_args: object) -> bool:
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", not_removed)

    if not admin:
        # Advisor-only bearer: the exact scope set an invited member holds.
        async def advisor_only_verify(self: Any, _token: str) -> dict[str, Any]:
            return {
                "sub": "fictional-advisor",
                "uc_uid": "fictional-advisor",
                "workspace_id": WS,
                "scope": "taxplan:advisor",
                "iss": "standalone",
                "aud": get_settings().KEYCLOAK_AUDIENCE,
            }

        monkeypatch.setattr(keycloak_mod.KeycloakVerifier, "verify", advisor_only_verify)
    # admin=True: the standalone verifier already carries
    # "taxplan:advisor taxplan:admin".

    import app.api.engagement as engagement_api

    app = create_app()

    async def _override_tenant_db() -> Any:
        yield FakeSession()

    app.dependency_overrides[engagement_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def test_advisor_reads_fee_routes_but_cannot_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advisor: 200 on both GETs (advisor pages), 403 on the fee PUT."""
    client = _app(monkeypatch, admin=False)
    assert client.get(BRANDING_URL, headers=AUTH).status_code == 200
    assert client.get(FEE_URL, headers=AUTH).status_code == 200
    assert client.put(FEE_URL, headers=AUTH, json={"fee_cents": 250_000}).status_code == 403


def test_admin_can_write_fee(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admin: 200 on the fee PUT, value recorded verbatim."""
    client = _app(monkeypatch, admin=True)
    put = client.put(FEE_URL, headers=AUTH, json={"fee_cents": 250_000})
    assert put.status_code == 200
    assert put.json()["fee_cents"] == 250_000
