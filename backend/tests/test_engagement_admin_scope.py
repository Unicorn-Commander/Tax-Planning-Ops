"""TPO-ADMIN-SCOPE: the /admin branding and fee routes require taxplan:admin.

GET /api/v1/admin/branding and GET/PUT /api/v1/admin/engagements/{client_id}/fee
sat under /admin but only required taxplan:advisor, so ANY advisor (including
invited members) could read the firm letterhead and write client advisory
fees. They now require the same admin scope the other admin-guarded writes
use (pattern copied from app/api/admin.py:28, put_tax_bracket_set).

Tests drive the production app with only the tenant-DB dependency overridden
and the bearer verifier pinned to advisor-only vs admin claims: an advisor
without the admin scope gets 403 on each of the three, an admin gets 200.
No database, no network; all subjects and hosts are fictional.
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


@pytest.mark.parametrize("admin", [False, True])
def test_branding_and_fee_routes_require_admin_scope(
    monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """Advisor without the admin scope: 403 on all three routes. Admin: 200."""
    client = _app(monkeypatch, admin=admin)
    expected = 200 if admin else 403

    assert client.get(BRANDING_URL, headers=AUTH).status_code == expected
    assert client.get(FEE_URL, headers=AUTH).status_code == expected
    put = client.put(FEE_URL, headers=AUTH, json={"fee_cents": 250_000})
    assert put.status_code == expected
    if admin:
        assert put.json()["fee_cents"] == 250_000
