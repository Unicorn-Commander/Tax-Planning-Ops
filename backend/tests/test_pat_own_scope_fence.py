"""TPO-FOUR-SMALL-1 (item 2): a personal token stays inside its own scope and
workspaces on GET /me, GET /workspaces, POST /workspaces and the MCP door.

In production every PAT is refused at these routes up front (the Ops-Center
entitlement check has no user bearer to verify for a PAT), so the fence was
never exercised. With the check OFF (the flag exists for the dev ring) a PAT
authenticates fine and the routes had no fence of their own:

- GET /workspaces and GET /me listed EVERY workspace the owner belongs to,
  not just the token's declared scope;
- POST /workspaces let a token provision a brand-new workspace for its owner,
  a tenant outside any declared scope.

The fix reads the token flag the middleware already stamps
(request.state.auth_via_pat): the two list routes return only the token's
declared workspaces and the create route refuses. The MCP twin holds because
the door exposes no tool for any of the three routes (guarded below) and its
tools/call re-authenticates against the backend with the caller's own bearer
and workspace selection, where the middleware fence applies. All subjects and
hosts are fictional.

Red on main: the three REST routes had no token fence, so a PAT scope [A] saw
and could provision the owner's B and C (the stubbed services recorded the
calls); the MCP tests guard the twin and pass on main.
"""

from __future__ import annotations

import base64
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jose import jwt

from app.core import auth as authmod
from app.core.config import get_settings
from app.db.session import get_tenant_db
from app.main import create_app
from app.mcp_proxy import load_tools

ISSUER = "https://auth.example.com/realms/uchub"
PUBLIC = "https://api.taxplanningops.example"
KID = "fictional-test-kid"
OWNER = "fictional-pat-fence-owner"
WS_A = UUID("00000000-0000-4000-8000-0000000002aa")
WS_B = UUID("00000000-0000-4000-8000-0000000002ab")
WS_C = UUID("00000000-0000-4000-8000-0000000002ac")
PAT_TOKEN = "tpo_pat_" + "b" * 43

_MCP_BASE = "http://mcp-door.test/api/v1"


class _Membership:
    """Just the row attributes the routes read off a membership."""

    def __init__(self, workspace_id: UUID, workspace_name: str, role: str) -> None:
        self.workspace_id = workspace_id
        self.workspace_name = workspace_name
        self.role = role


def _rows() -> list[_Membership]:
    """The owner's full membership list: A, B and C."""
    return [
        _Membership(WS_A, "Alpha firm", "owner"),
        _Membership(WS_B, "Beta firm", "owner"),
        _Membership(WS_C, "Gamma firm", "advisor"),
    ]


class _FakeSession:
    """The tenant session the routes receive: only the name lookup GET /me
    runs against it; every service call is stubbed."""

    async def scalar(self, statement: Any) -> str:
        del statement
        return "Alpha firm"


# --- app plumbing -----------------------------------------------------------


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


def _app(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    _env(monkeypatch)

    async def _fake_db() -> Any:
        return _FakeSession()

    application = create_app()
    application.dependency_overrides[get_tenant_db] = _fake_db
    return TestClient(application)


def _no_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """No database here: the caller has no removal on record (TPO-REMOVE-1)."""

    async def _removed(keys: tuple[str, ...], workspace_id: UUID) -> bool:
        del keys, workspace_id
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", _removed)


def _pat_env(monkeypatch: pytest.MonkeyPatch, scope: tuple[UUID, ...]) -> None:
    from app.security.pat import PATRow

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
        return pat if raw_token == PAT_TOKEN else None

    async def _touch(pat_id: UUID) -> None:
        del pat_id

    async def _member(uc_uid: str, workspace_id: UUID) -> bool:
        return uc_uid == OWNER and workspace_id in (WS_A, WS_B, WS_C)

    monkeypatch.setattr(authmod, "find_active_pat_by_token", _find)
    monkeypatch.setattr(authmod, "_touch_pat_last_used", _touch)
    monkeypatch.setattr(authmod, "async_session_maker", lambda: _Session())
    monkeypatch.setattr(authmod, "is_workspace_member", _member)
    _no_removal(monkeypatch)


def _stub_memberships(monkeypatch: pytest.MonkeyPatch, rows: list[_Membership]) -> None:
    import app.api.me as me_api
    import app.api.workspaces as workspaces_api

    async def fake_list(db: Any, *, uc_uid: str) -> list[_Membership]:
        del db
        assert uc_uid == OWNER
        return list(rows)

    monkeypatch.setattr(workspaces_api, "list_my_memberships", fake_list)
    monkeypatch.setattr(me_api, "list_my_memberships", fake_list)


def _stub_me_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.api.me as me_api

    async def _ensure_home(db: Any, **kwargs: Any) -> bool:
        del db, kwargs
        return False

    async def _removed_ids(keys: Any, workspace_ids: Any) -> set[UUID]:
        del keys, workspace_ids
        return set()

    monkeypatch.setattr(me_api, "ensure_home_membership", _ensure_home)
    monkeypatch.setattr(me_api, "removed_workspace_ids", _removed_ids)


def _stub_create_workspace(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import app.api.workspaces as workspaces_api

    calls: list[dict[str, Any]] = []

    async def fake_create(*, uc_uid: str, name: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        calls.append({"uc_uid": uc_uid, "name": name})
        return {"workspace_id": UUID(int=0x99), "name": name, "role": "owner"}

    monkeypatch.setattr(workspaces_api, "create_workspace", fake_create)
    return calls


# --- the REST fence ---------------------------------------------------------


def test_pat_get_workspaces_lists_only_its_own_workspaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PAT scope [A] over an owner who belongs to A, B and C: the switcher
    listing must contain only A (red on main: it listed all three)."""
    client = _app(monkeypatch)
    _pat_env(monkeypatch, (WS_A,))
    _stub_memberships(monkeypatch, _rows())

    response = client.get(
        "/api/v1/workspaces", headers={"Authorization": f"Bearer {PAT_TOKEN}"}
    )
    assert response.status_code == 200
    body = response.json()
    assert [w["workspaceId"] for w in body] == [str(WS_A)]


def test_pat_get_me_lists_only_its_own_workspaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /me for a PAT scope [A]: the workspaces list and the selectable
    set stay inside the declared scope (red on main: both carried B and C)."""
    client = _app(monkeypatch)
    _pat_env(monkeypatch, (WS_A,))
    _stub_memberships(monkeypatch, _rows())
    _stub_me_helpers(monkeypatch)

    response = client.get("/api/v1/me", headers={"Authorization": f"Bearer {PAT_TOKEN}"})
    assert response.status_code == 200
    body = response.json()
    assert body["workspace_id"] == str(WS_A)
    assert [w["workspaceId"] for w in body["workspaces"]] == [str(WS_A)]
    assert body["authorized_workspace_ids"] == [str(WS_A)]


def test_pat_cannot_create_a_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /workspaces with a PAT: a token stays inside its own scope and
    workspaces; provisioning a new tenant is outside any declared scope, and
    the writer must never run (red on main: it ran and answered 201)."""
    client = _app(monkeypatch)
    _pat_env(monkeypatch, (WS_A,))
    calls = _stub_create_workspace(monkeypatch)

    response = client.post(
        "/api/v1/workspaces",
        headers={"Authorization": f"Bearer {PAT_TOKEN}"},
        json={"name": "Token's new firm"},
    )
    assert response.status_code == 403
    assert "token" in response.json()["detail"]
    assert calls == []


def test_human_get_workspaces_is_unfiltered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard: a real session keeps seeing every workspace it belongs to (the
    fence is a token fence, not a membership change)."""
    client = _app(monkeypatch)
    _enable_human_auth(monkeypatch)
    _stub_memberships(monkeypatch, _rows())

    response = client.get(
        "/api/v1/workspaces",
        headers={"Authorization": f"Bearer {_human_token(WS_A, (WS_A, WS_B, WS_C))}"},
    )
    assert response.status_code == 200
    assert [w["workspaceId"] for w in response.json()] == [
        str(WS_A),
        str(WS_B),
        str(WS_C),
    ]


def test_human_can_still_create_a_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard: POST /workspaces still provisions for an interactive session."""
    client = _app(monkeypatch)
    _enable_human_auth(monkeypatch)
    calls = _stub_create_workspace(monkeypatch)

    response = client.post(
        "/api/v1/workspaces",
        headers={"Authorization": f"Bearer {_human_token(WS_A, (WS_A,))}"},
        json={"name": "New firm"},
    )
    assert response.status_code == 201
    assert calls == [{"uc_uid": OWNER, "name": "New firm"}]


# --- the MCP twin -----------------------------------------------------------


def test_mcp_door_refuses_pat_workspace_outside_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The door re-authenticates every request against the backend with the
    caller's own bearer and selection: a PAT scope [A] presenting B by header
    is refused at the door (the middleware fence, not a door-specific rule)."""
    seen: list[dict[str, Any]] = []
    client = _mcp_app(monkeypatch, seen)
    _pat_env(monkeypatch, (WS_A,))

    response = client.post(
        "/api/v1/mcp",
        headers={
            "Authorization": f"Bearer {PAT_TOKEN}",
            "X-Workspace-Id": str(WS_B),
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    assert response.status_code == 403
    assert seen == []


def test_mcp_door_forwards_the_pat_callers_own_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tools/call with a workspace selection the PAT did not declare is
    forwarded VERBATIM (same bearer, same X-Workspace-Id) to the loopback
    backend, which fences it on re-auth: the door adds no privilege of its
    own and rewrites nothing."""
    seen: list[dict[str, Any]] = []
    client = _mcp_app(monkeypatch, seen)
    _pat_env(monkeypatch, (WS_A,))

    response = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {PAT_TOKEN}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "save_memo",
                "arguments": {
                    "tax_year_id": str(UUID(int=0x42)),
                    "body_md": "x",
                    "workspace_id": str(WS_B),
                },
            },
        },
    )
    assert response.status_code == 200
    assert len(seen) == 1
    assert seen[0]["headers"]["Authorization"] == f"Bearer {PAT_TOKEN}"
    assert seen[0]["headers"]["X-Workspace-Id"] == str(WS_B)


def test_mcp_registry_exposes_no_tool_for_the_three_gates(
) -> None:
    """The MCP twin of GET /me, GET /workspaces and POST /workspaces would be
    a tool whose route is one of those three; the registry has none, so the
    door cannot reach an unfenced copy of the gate (guard)."""
    fenced_paths = {"/api/v1/me", "/api/v1/workspaces"}
    offenders = [
        tool["name"]
        for tool in load_tools()
        if tool["route"].split(" ", 1)[1].rstrip("/") in fenced_paths
    ]
    assert offenders == []


# --- human token helpers (JWKS stubbed, RSA in-process) ----------------------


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


def _human_token(workspace_id: UUID, workspaces: tuple[UUID, ...]) -> str:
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


def _enable_human_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.integrations.keycloak as keycloak_mod

    monkeypatch.setattr(keycloak_mod.httpx, "AsyncClient", _JWKSClient)
    _no_removal(monkeypatch)


def _mcp_app(monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, Any]]) -> TestClient:
    import app.api.mcp as mcp_door
    import app.mcp_proxy as mcp_proxy

    async def fake_execute(req: dict[str, Any], **kwargs: Any) -> Any:
        del kwargs
        seen.append(req)
        return {"ok": True}

    monkeypatch.setattr(mcp_proxy, "DEFAULT_API_URL", _MCP_BASE)
    monkeypatch.setattr(mcp_proxy, "execute_request", fake_execute)
    monkeypatch.setattr(mcp_door, "DEFAULT_API_URL", _MCP_BASE)
    monkeypatch.setattr(mcp_door, "execute_request", fake_execute)
    return _app(monkeypatch)
