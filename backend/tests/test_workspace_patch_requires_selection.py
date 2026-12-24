"""TPO-FOUR-SMALL-1 (item 1): PATCH /api/v1/workspaces/{workspace_id} takes the
_same selected-workspace fence its neighbours take.

GET/POST /workspaces/{id}/members, POST /workspaces/{id}/invitations and
DELETE /workspaces/{id}/members/{uc_uid} all refuse a path workspace the
middleware did not select for this request (403 "workspace selector is not
authorized for this token"). The rename route was the one path-addressed
workspace route that skipped _require_selected_workspace, so a caller selected
into workspace A could rename workspace B, a path the middleware never
selected for this request, whenever the rename service happened to accept it
(the caller owns B). These tests drive the real app with a stubbed rename
service and assert the route refuses the mismatch before the service is ever
called. All subjects and hosts are fictional.

Red on main: patch_workspace did not call _require_selected_workspace, so the
mismatched rename went straight through to the (stubbed) service and answered
200.
"""

from __future__ import annotations

import base64
import time
from typing import Any
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jose import jwt

from app.core import auth as authmod
from app.core.config import get_settings
from app.main import create_app

ISSUER = "https://auth.example.com/realms/uchub"
PUBLIC = "https://api.taxplanningops.example"
KID = "fictional-test-kid"
OWNER = "fictional-patch-owner"
WS_A = UUID("00000000-0000-4000-8000-0000000001aa")
WS_B = UUID("00000000-0000-4000-8000-0000000001ab")

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_PEM = _PRIVATE.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
_NUMBERS = _PRIVATE.public_key().public_numbers()


def _b64_int(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    raw = value.to_bytes(length, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


PUBLIC_JWK = {
    "kty": "RSA",
    "kid": KID,
    "use": "sig",
    "alg": "RS256",
    "n": _b64_int(_NUMBERS.n),
    "e": _b64_int(_NUMBERS.e),
}


class _JWKSResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"keys": [PUBLIC_JWK]}


class _JWKSClient:
    def __init__(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    async def __aenter__(self) -> _JWKSClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        del exc
        return False

    async def get(self, url: str) -> _JWKSResponse:
        del url
        return _JWKSResponse()


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "false")
    monkeypatch.setenv("PUBLIC_BASE_URL", PUBLIC)
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("KEYCLOAK_CLIENT_ID", "tax-planning-ops")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "tax-planning-ops")
    monkeypatch.setenv("KEYCLOAK_EXPECTED_AUDIENCES", "")
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    get_settings.cache_clear()


def _rename_recorder(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, UUID, str]]:
    """Patch the rename service the route calls (record, no database)."""
    calls: list[tuple[str, UUID, str]] = []

    async def fake_rename(uc_uid: str, workspace_id: UUID, name: str) -> dict[str, Any]:
        calls.append((uc_uid, workspace_id, name))
        return {"workspace_id": workspace_id, "name": name}

    import app.api.workspaces as workspaces_api

    monkeypatch.setattr(workspaces_api, "rename_workspace", fake_rename)
    return calls


def _no_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """No database here: the caller has no removal on record (TPO-REMOVE-1)."""

    async def _removed(keys: tuple[str, ...], workspace_id: UUID) -> bool:
        del keys, workspace_id
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", _removed)


def _pat_env(monkeypatch: pytest.MonkeyPatch, scope: tuple[UUID, ...]) -> None:
    from datetime import UTC, datetime

    from app.security.pat import PATRow

    token = "tpo_pat_" + "a" * 43
    pat = PATRow(
        id=UUID(int=0x77),
        owner_uc_uid=OWNER,
        name="fictional-laptop",
        secret_prefix="tpo_pat_f1c0",  # noqa: S106
        scopes=("taxplan:advisor",),
        workspace_scope=scope,
        expires_at=None,
        created_at=datetime.now(UTC),
        last_used_at=None,
        revoked_at=None,
    )

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    async def _find(session: Any, raw_token: str) -> Any:
        return pat if raw_token == token else None

    async def _touch(pat_id: UUID) -> None:
        del pat_id

    async def _member(uc_uid: str, workspace_id: UUID) -> bool:
        return uc_uid == OWNER and workspace_id in (WS_A, WS_B)

    monkeypatch.setattr(authmod, "find_active_pat_by_token", _find)
    monkeypatch.setattr(authmod, "_touch_pat_last_used", _touch)
    monkeypatch.setattr(authmod, "async_session_maker", lambda: _Session())
    monkeypatch.setattr(authmod, "is_workspace_member", _member)
    _no_removal(monkeypatch)


def _human_token(
    workspace_id: UUID, workspaces: tuple[UUID, ...]
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": OWNER,
        "uc_uid": OWNER,
        "aud": "tax-planning-ops",
        "azp": "tax-planning-ops",
        "iat": now,
        "exp": now + 600,
        "scope": "openid profile taxplan:advisor",
        "workspace_id": str(workspace_id),
        "workspaces": [{"workspaceId": str(w)} for w in workspaces],
    }
    encoded = jwt.encode(claims, _PRIVATE_PEM, algorithm="RS256", headers={"kid": KID})
    assert isinstance(encoded, str)
    return encoded


def test_pat_selected_into_a_cannot_rename_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PAT whose declared scope is [A] enters A; renaming B by path is the
    mismatched shape and must be refused before the rename service runs (the
    PAT owner does own B, so only this fence stops it)."""
    _env(monkeypatch)
    _pat_env(monkeypatch, (WS_A,))
    calls = _rename_recorder(monkeypatch)
    client = TestClient(create_app())

    response = client.patch(
        f"/api/v1/workspaces/{WS_B}",
        headers={"Authorization": "Bearer tpo_pat_" + "a" * 43},
        json={"name": "Renamed by path"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == (
        "workspace selector is not authorized for this token"
    )
    assert calls == []


def test_pat_selected_into_a_can_rename_a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fence follows the selection: the same PAT renaming the selected
    workspace (A by path) still works."""
    _env(monkeypatch)
    _pat_env(monkeypatch, (WS_A,))
    calls = _rename_recorder(monkeypatch)
    client = TestClient(create_app())

    response = client.patch(
        f"/api/v1/workspaces/{WS_A}",
        headers={"Authorization": "Bearer tpo_pat_" + "a" * 43},
        json={"name": "New name"},
    )
    assert response.status_code == 200
    assert response.json()["workspaceId"] == str(WS_A)
    assert calls == [(OWNER, WS_A, "New name")]


def test_human_selected_into_a_can_rename_a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive: the person selected into A (its primary claim) renames A,
    the selected workspace, and the rename still happens (the fence keeps
    the matching path, like the PAT positive above)."""
    _env(monkeypatch)
    import app.integrations.keycloak as keycloak_mod

    monkeypatch.setattr(keycloak_mod.httpx, "AsyncClient", _JWKSClient)
    _no_removal(monkeypatch)
    calls = _rename_recorder(monkeypatch)
    client = TestClient(create_app())

    token = _human_token(WS_A, (WS_A, WS_B))
    response = client.patch(
        f"/api/v1/workspaces/{WS_A}",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "New name"},
    )
    assert response.status_code == 200
    assert response.json()["workspaceId"] == str(WS_A)
    assert calls == [(OWNER, WS_A, "New name")]


def test_human_selected_into_a_cannot_rename_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A human session selected into A (its primary claim) cannot rename B by
    path, even though the token's claims cover both A and B and the owner owns
    both: the path must be the selected workspace."""
    _env(monkeypatch)
    import app.integrations.keycloak as keycloak_mod

    monkeypatch.setattr(keycloak_mod.httpx, "AsyncClient", _JWKSClient)
    _no_removal(monkeypatch)
    calls = _rename_recorder(monkeypatch)
    client = TestClient(create_app())

    token = _human_token(WS_A, (WS_A, WS_B))
    response = client.patch(
        f"/api/v1/workspaces/{WS_B}",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "Renamed by path"},
    )
    assert response.status_code == 403
    assert calls == []


def test_human_selected_into_b_by_header_cannot_rename_a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fence tracks the SELECTED workspace, not the primary claim: the
    session selects B by header (allowed by its claims), so the mismatched
    path is now A."""
    _env(monkeypatch)
    import app.integrations.keycloak as keycloak_mod

    monkeypatch.setattr(keycloak_mod.httpx, "AsyncClient", _JWKSClient)
    _no_removal(monkeypatch)
    calls = _rename_recorder(monkeypatch)
    client = TestClient(create_app())

    token = _human_token(WS_A, (WS_A, WS_B))
    response = client.patch(
        f"/api/v1/workspaces/{WS_A}",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Workspace-Id": str(WS_B),
        },
        json={"name": "Renamed by path"},
    )
    assert response.status_code == 403
    assert calls == []
