"""TPO-REMOVE-1 end to end: a real app-side removal beats a token's claim.

The hole: removal is a soft delete (workspace_membership.deleted_at), the claim
success path in the auth middleware never read the membership row, and the data
RLS gates only on current_workspace_id() — so a member an owner removed in the
app kept full read/write on a token that still carried the workspace_id claim
while Ops-Center still granted the app. This file proves the fix against a real
Postgres: the owner removes a member through the SANCTIONED app path
(DELETE /api/v1/workspaces/{ws}/members/{uc_uid}, the 0024 definer soft
delete) and the member's claim token — same bearer, same Ops-Center grant —
then gets 403 membership_inactive on GET /api/v1/clients (200 before) and a
refused POST /api/v1/clients; the MCP door (tools/call forwarded over loopback)
is refused the same way. A claim user with NO row keeps 200; a removed member
re-added through the sanctioned path (owner member re-add, which restores
deleted_at) gets 200 again; a member removed from workspace A still reaches
workspace B (the tombstone is per workspace); a database error on the
membership read fails closed (the app role's SELECT is revoked for the length
of one request, which is a 500, never an admission). Service
accounts and PATs are covered by the unit file. Ops-Center and the Keycloak
JWKS are an httpx.MockTransport: no network. All subjects, orgs and hosts are
fictional.

Skips unless TPO_TEST_OWNER_DATABASE_URL points at a migrated DB and the app's
DATABASE_URL (and TPO_TEST_DATABASE_URL) point at the same DB as the NOBYPASSRLS
app role; in CI's integration run a skip is a failure (_database_or_fail).
"""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

pytestmark = pytest.mark.integration

asyncpg = pytest.importorskip("asyncpg")

ISSUER = "https://auth.example.com/realms/uchub"
JWKS_URL = "https://auth.example.com/jwks"
OPS_CENTER = "https://ops-center.example.com"
KID = "fictional-remove-kid"
FIRM_NAME = "Fictional Birch Tax Partners"
INACTIVE = "membership_inactive"

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_PEM = _PRIVATE.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
_NUMBERS = _PRIVATE.public_key().public_numbers()


def _b64_int(value: int) -> str:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


PUBLIC_JWK = {
    "kty": "RSA",
    "kid": KID,
    "use": "sig",
    "alg": "RS256",
    "n": _b64_int(_NUMBERS.n),
    "e": _b64_int(_NUMBERS.e),
}


ORG_A = "11111111-2222-4333-8444-555555555555"


def _body(authorized: bool, org_id: str = ORG_A) -> dict[str, Any]:
    return {
        "org_id": org_id if authorized else None,
        "org_name": None,
        "display_name": None,
        "slug": None,
        "tier": "professional" if authorized else None,
        "role": "member" if authorized else None,
        "entitlements": ["tax_ops_access"] if authorized else [],
        "authorized": authorized,
    }


def ENTITLED(request: httpx.Request) -> httpx.Response:  # noqa: N802
    """Ops-Center entitles the caller in the workspace's own org (A)."""
    return httpx.Response(200, json=_body(True, request.url.params.get("org_id", ORG_A)))


def _sign(sub: str, **extra: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": sub,
        "uc_uid": sub,
        "aud": "tax-planning-ops",
        "azp": "tax-planning-ops",
        "iat": now,
        "exp": now + 600,
        "scope": "openid taxplan:advisor",
    }
    claims.update(extra)
    encoded = jwt.encode(claims, _PRIVATE_PEM, algorithm="RS256", headers={"kid": KID})
    assert isinstance(encoded, str)
    return encoded


DATABASE_ENV = ("DATABASE_URL", "TPO_TEST_DATABASE_URL", "TPO_TEST_OWNER_DATABASE_URL")


@pytest.fixture(autouse=True)
def _database_or_fail(request: pytest.FixtureRequest) -> None:
    """Skip without a database, except where the suite claims to have one: in a
    ``-m integration`` run in CI, or with the app's DATABASE_URL set, a skip of
    this file is a failure (the fence would go untested with a green run)."""
    missing = [name for name in DATABASE_ENV if not os.environ.get(name)]
    if not missing:
        return
    integration_run = request.config.option.markexpr == "integration"
    if integration_run and (os.environ.get("CI") or os.environ.get("DATABASE_URL")):
        pytest.fail(f"must not be skipped in an integration run; not set: {missing}")
    pytest.skip(f"not set: {missing}")


def _owner_dsn() -> str:
    return os.environ["TPO_TEST_OWNER_DATABASE_URL"]


@pytest.fixture
async def admin_conn():
    conn = await asyncpg.connect(_owner_dsn())
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
def make_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Any]]:
    """Build the real app with the door ON and a fake Ops-Center (always
    entitled in org A) + the Keycloak JWKS; no network."""
    import asyncio

    from starlette.testclient import TestClient

    from app.core.config import get_settings
    from app.db.session import close_db
    from app.integrations import control_plane
    from app.main import create_app
    from app.mcp_proxy import DEFAULT_API_URL

    opened: list[TestClient] = []
    ops_calls: list[httpx.Request] = []
    real = httpx.AsyncClient

    async def route(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(f"{DEFAULT_API_URL}/"):
            # The MCP door's loopback call: served by the same app, in-process.
            loopback = httpx.ASGITransport(app=opened[0].app)
            return await loopback.handle_async_request(request)
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json={"keys": [PUBLIC_JWK]})
        assert str(request.url).startswith(f"{OPS_CENTER}/api/v1/entitlements")
        ops_calls.append(request)
        return ENTITLED(request)

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(route)
        return real(*args, **kwargs)

    for key, value in {
        "ENV": "test",
        "STANDALONE_MODE": "false",
        "KEYCLOAK_ISSUER": ISSUER,
        "KEYCLOAK_JWKS_URL": JWKS_URL,
        "KEYCLOAK_CLIENT_ID": "tax-planning-ops",
        "KEYCLOAK_AUDIENCE": "tax-planning-ops",
        "KEYCLOAK_EXPECTED_AUDIENCES": "",
        "MCP_ALLOWED_ORIGINS": "",
        "CORS_ORIGINS": '["http://localhost:3000"]',
        "ENTITLEMENT_CHECK_ENABLED": "true",
        "OPS_CENTER_URL": OPS_CENTER,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    getattr(control_plane, "clear_entitlement_cache", lambda: None)()
    get_settings.cache_clear()
    # An unhandled error must be seen the way a caller sees it: as a 500.
    client = TestClient(create_app(), raise_server_exceptions=False)
    client.__enter__()
    opened.append(client)
    try:
        yield lambda: client
    finally:
        for c in opened:
            c.__exit__(None, None, None)
        asyncio.run(close_db())
        get_settings.cache_clear()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _seed_firm(
    admin_conn: Any, owner_sub: str, firm_ws: UUID, org: str = ORG_A
) -> None:
    """Seed a firm workspace bound to ``org`` with an ACTIVE owner row (the
    sanctioned provisioning shape: workspaces row + membership row)."""
    await admin_conn.execute(
        "INSERT INTO workspaces (id, name, org_id) VALUES ($1, $2, $3::uuid)",
        str(firm_ws),
        FIRM_NAME,
        org,
    )
    await admin_conn.execute(
        "INSERT INTO workspace_membership "
        "(id, user_uc_uid, workspace_id, workspace_name, role) "
        "VALUES (gen_random_uuid(), $1, $2, $3, 'owner')",
        owner_sub,
        str(firm_ws),
        FIRM_NAME,
    )


async def _tombstone(admin_conn: Any, uc_uid: str, firm_ws: UUID) -> bool:
    deleted = await admin_conn.fetchval(
        "SELECT deleted_at IS NOT NULL FROM workspace_membership "
        "WHERE user_uc_uid = $1 AND workspace_id = $2",
        uc_uid,
        str(firm_ws),
    )
    return bool(deleted)


def _mcp_call(
    client: Any, token: str, name: str, arguments: dict[str, Any]
) -> tuple[int, Any]:
    """One tools/call through the MCP door (the same loopback-forwarding path
    the door uses in production). Returns (http status, parsed body): a bearer
    the middleware refuses is 403'd at the door itself, before JSON-RPC runs —
    that IS the MCP refusal (the loopback-forwarded REST call dies in the same
    middleware, so it cannot execute)."""
    response = client.post(
        "/api/v1/mcp",
        headers=_auth(token),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    body: Any = None
    if response.content:
        try:
            body = response.json()
        except ValueError:
            body = response.text
    return response.status_code, body


async def test_removed_member_beats_claim_on_rest_and_mcp(
    make_client: Any, admin_conn: Any
) -> None:
    """The hole, end to end: a member an owner removed in the app (via the
    sanctioned REST removal) keeps a token with the workspace_id claim and an
    Ops-Center grant. Before the fix: GET /api/v1/clients 200, POST accepted.
    After: both 403 membership_inactive; the MCP door refuses the same bearer."""
    owner_sub = f"fictional-owner-{uuid4()}"
    member_sub = f"fictional-member-{uuid4()}"
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    owner_token = _sign(owner_sub, workspace_id=str(firm_ws))
    member_token = _sign(member_sub, workspace_id=str(firm_ws))
    client = make_client()

    # The owner adds the member through the sanctioned path (201).
    added = client.post(
        f"/api/v1/workspaces/{firm_ws}/members",
        headers=_auth(owner_token),
        json={"uc_uid": member_sub},
    )
    assert added.status_code == 201, added.text
    assert await _tombstone(admin_conn, member_sub, firm_ws) is False

    # The member transacts with the claim token: 200 before the removal.
    listing = client.get("/api/v1/clients", headers=_auth(member_token))
    assert listing.status_code == 200, listing.text
    created = client.post(
        "/api/v1/clients",
        headers=_auth(member_token),
        json={"display_name": "Fictional Client A"},
    )
    assert created.status_code in (200, 201), created.text

    # The owner removes the member in the app (the soft delete).
    removed = client.delete(
        f"/api/v1/workspaces/{firm_ws}/members/{member_sub}",
        headers=_auth(owner_token),
    )
    assert removed.status_code == 200, removed.text
    assert await _tombstone(admin_conn, member_sub, firm_ws) is True

    # Same bearer, same claim, same Ops-Center grant: now refused.
    listing = client.get("/api/v1/clients", headers=_auth(member_token))
    assert listing.status_code == 403, listing.text
    assert listing.json()["detail"].startswith(INACTIVE)
    created = client.post(
        "/api/v1/clients",
        headers=_auth(member_token),
        json={"display_name": "Fictional Client B"},
    )
    assert created.status_code == 403, created.text
    assert created.json()["detail"].startswith(INACTIVE)

    # The MCP door refuses the same bearer at the door itself (the middleware
    # covers /api/v1/mcp): 403 membership_inactive, no JSON-RPC executed, so
    # the loopback-forwarded create_client cannot run.
    status_mcp, _ = _mcp_call(
        client,
        member_token,
        "create_client",
        {"body": {"display_name": "Fictional MCP Client"}},
    )
    assert status_mcp == 403

    # The owner is unaffected (their row is still active).
    assert client.get("/api/v1/clients", headers=_auth(owner_token)).status_code == 200


async def test_readded_member_is_admitted_again(
    make_client: Any, admin_conn: Any
) -> None:
    """A removed member re-added through the sanctioned path (owner member
    re-add, which restores deleted_at to NULL) is admitted again on the SAME
    claim token: the tombstone is live state, not a permanent block."""
    owner_sub = f"fictional-owner-{uuid4()}"
    member_sub = f"fictional-member-{uuid4()}"
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    owner_token = _sign(owner_sub, workspace_id=str(firm_ws))
    member_token = _sign(member_sub, workspace_id=str(firm_ws))
    client = make_client()

    added = client.post(
        f"/api/v1/workspaces/{firm_ws}/members",
        headers=_auth(owner_token),
        json={"uc_uid": member_sub},
    )
    assert added.status_code == 201, added.text
    assert client.delete(
        f"/api/v1/workspaces/{firm_ws}/members/{member_sub}", headers=_auth(owner_token)
    ).status_code == 200
    assert await _tombstone(admin_conn, member_sub, firm_ws) is True
    assert client.get("/api/v1/clients", headers=_auth(member_token)).status_code == 403

    readded = client.post(
        f"/api/v1/workspaces/{firm_ws}/members",
        headers=_auth(owner_token),
        json={"uc_uid": member_sub},
    )
    assert readded.status_code == 201, readded.text
    assert await _tombstone(admin_conn, member_sub, firm_ws) is False
    assert client.get("/api/v1/clients", headers=_auth(member_token)).status_code == 200


async def test_claim_user_with_no_membership_row_is_unchanged(
    make_client: Any, admin_conn: Any
) -> None:
    """A claim user with NO membership row (managed access, Ops-Center-owned)
    keeps today's claim admission: 200 on the client list, no membership row
    written by the request itself."""
    sub = f"fictional-managed-{uuid4()}"
    firm_ws = uuid4()
    await admin_conn.execute(
        "INSERT INTO workspaces (id, name, org_id) VALUES ($1, $2, $3::uuid)",
        str(firm_ws),
        FIRM_NAME,
        ORG_A,
    )
    token = _sign(sub, workspace_id=str(firm_ws))
    client = make_client()
    response = client.get("/api/v1/clients", headers=_auth(token))
    assert response.status_code == 200, response.text
    rows = await admin_conn.fetchval(
        "SELECT count(*) FROM workspace_membership WHERE user_uc_uid = $1", sub
    )
    assert rows == 0


async def test_removed_from_a_still_reaches_b(make_client: Any, admin_conn: Any) -> None:
    """A member removed from workspace A (tombstone on A) who is a member of B
    and carries a claim for both still reaches B: the tombstone is per
    (workspace, user), never global to the subject."""
    owner_sub = f"fictional-owner-{uuid4()}"
    member_sub = f"fictional-member-{uuid4()}"
    ws_a = uuid4()
    ws_b = uuid4()
    await _seed_firm(admin_conn, owner_sub, ws_a)
    await _seed_firm(admin_conn, owner_sub, ws_b)
    owner_token = _sign(owner_sub, workspace_id=str(ws_a))
    member_claims = {
        "workspace_id": str(ws_a),
        "workspaces": [{"workspaceId": str(ws_a)}, {"workspaceId": str(ws_b)}],
    }
    member_token = _sign(member_sub, **member_claims)
    client = make_client()

    for ws in (ws_a, ws_b):
        assert (
            client.post(
                f"/api/v1/workspaces/{ws}/members",
                headers={**_auth(owner_token), "X-Workspace-Id": str(ws)},
                json={"uc_uid": member_sub},
            ).status_code
            == 201
        )
    # Active in both: admitted on A.
    assert client.get("/api/v1/clients", headers=_auth(member_token)).status_code == 200
    # Removed from A only.
    assert (
        client.delete(
            f"/api/v1/workspaces/{ws_a}/members/{member_sub}",
            headers={**_auth(owner_token), "X-Workspace-Id": str(ws_a)},
        ).status_code
        == 200
    )
    assert await _tombstone(admin_conn, member_sub, ws_a) is True
    assert await _tombstone(admin_conn, member_sub, ws_b) is False
    # A is refused, B is still reached.
    refused_a = client.get(
        "/api/v1/clients", headers={**_auth(member_token), "X-Workspace-Id": str(ws_a)}
    )
    assert refused_a.status_code == 403
    assert refused_a.json()["detail"].startswith(INACTIVE)
    reached_b = client.get(
        "/api/v1/clients", headers={**_auth(member_token), "X-Workspace-Id": str(ws_b)}
    )
    assert reached_b.status_code == 200, reached_b.text


async def test_membership_read_error_fails_closed(make_client: Any, admin_conn: Any) -> None:
    """A REAL database failure on the tombstone read, driven through the whole
    app: the app role loses SELECT on workspace_membership, so the middleware's
    lookup dies with 'permission denied'. A caller whose claim admits them a
    moment earlier (and again once the grant is back) must get an error, never
    the route. The request runs on the client fixture's loop, which disposes
    the app's pool on exit: the test's own loop never touches the app engine."""
    sub = f"fictional-outage-{uuid4()}"
    firm_ws = uuid4()
    await admin_conn.execute(
        "INSERT INTO workspaces (id, name, org_id) VALUES ($1, $2, $3::uuid)",
        str(firm_ws),
        FIRM_NAME,
        ORG_A,
    )
    token = _sign(sub, workspace_id=str(firm_ws))
    client = make_client()
    assert client.get("/api/v1/clients", headers=_auth(token)).status_code == 200
    try:
        await admin_conn.execute(
            "REVOKE SELECT ON workspace_membership FROM tax_planning_ops_app"
        )
        during = client.get("/api/v1/clients", headers=_auth(token))
        during_write = client.post(
            "/api/v1/clients",
            headers=_auth(token),
            json={"display_name": "Fictional Outage Client"},
        )
    finally:
        await admin_conn.execute(
            "GRANT SELECT ON workspace_membership TO tax_planning_ops_app"
        )
    assert during.status_code == 500
    assert during_write.status_code == 500
    # Restored: the same bearer is admitted again, and the write never landed.
    after = client.get("/api/v1/clients", headers=_auth(token))
    assert after.status_code == 200
    assert "Fictional Outage Client" not in after.text


@pytest.mark.parametrize("stored_under", ["sub", "uc_uid"])
async def test_removal_under_any_key_the_token_carries(
    make_client: Any, admin_conn: Any, stored_under: str
) -> None:
    """The production shape: sub (a Keycloak id) and uc_uid differ. The owner
    added and removed the person under ONE of them; the token carries both and
    is refused. Added back under the OTHER key, they are in again: the old
    tombstone stays, the active row wins."""
    owner_sub = f"fictional-owner-{uuid4()}"
    keys = {"sub": str(uuid4()), "uc_uid": f"fictional-uid-{uuid4()}"}
    other = keys["uc_uid" if stored_under == "sub" else "sub"]
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    owner = _auth(_sign(owner_sub, workspace_id=str(firm_ws)))
    member = _auth(_sign(keys["sub"], uc_uid=keys["uc_uid"], workspace_id=str(firm_ws)))
    members = f"/api/v1/workspaces/{firm_ws}/members"
    client = make_client()

    assert client.post(members, headers=owner, json={"uc_uid": keys[stored_under]}).status_code == 201
    assert client.get("/api/v1/clients", headers=member).status_code == 200
    assert client.delete(f"{members}/{keys[stored_under]}", headers=owner).status_code == 200
    refused = client.get("/api/v1/clients", headers=member)
    assert refused.status_code == 403
    assert refused.json()["detail"].startswith(INACTIVE)
    assert client.post(members, headers=owner, json={"uc_uid": other}).status_code == 201
    assert await _tombstone(admin_conn, keys[stored_under], firm_ws) is True
    assert client.get("/api/v1/clients", headers=member).status_code == 200


async def test_lookups_name_the_user_and_never_lean_on_rls(
    monkeypatch: pytest.MonkeyPatch, admin_conn: Any
) -> None:
    """With a session that BYPASSES row security (the owner role), one person's
    row must not answer for another: not a removal, not an active row, not a
    membership."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.services import workspaces

    owner_sub, removed, stranger = (f"fictional-{n}-{uuid4()}" for n in ("owner", "out", "none"))
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    await admin_conn.execute(
        "INSERT INTO workspace_membership "
        "(id, user_uc_uid, workspace_id, workspace_name, role, deleted_at) "
        "VALUES (gen_random_uuid(), $1, $2, $3, 'member', now())",
        removed,
        str(firm_ws),
        FIRM_NAME,
    )
    engine = create_async_engine(
        _owner_dsn().replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
    )
    monkeypatch.setattr(workspaces, "async_session_maker", async_sessionmaker(engine))
    try:
        assert await workspaces.membership_is_removed((removed,), firm_ws) is True
        assert await workspaces.membership_is_removed((owner_sub,), firm_ws) is False
        assert await workspaces.membership_is_removed((stranger,), firm_ws) is False
        assert await workspaces.is_workspace_member(owner_sub, firm_ws) is True
        assert await workspaces.is_workspace_member(removed, firm_ws) is False
        assert await workspaces.is_workspace_member(stranger, firm_ws) is False
        assert await workspaces.active_workspace_ids(owner_sub) == [firm_ws]
        assert await workspaces.active_workspace_ids(removed) == []
        assert await workspaces.active_workspace_ids(stranger) == []
    finally:
        await engine.dispose()


async def _removed_member(
    client: Any, admin_conn: Any, *, sub: str | None = None, uc_uid: str | None = None
) -> tuple[UUID, dict[str, str], dict[str, str], str]:
    """A firm whose owner added a member and removed them again, through the
    API. Returns (workspace, owner headers, removed member headers, member key)."""
    owner_sub = f"fictional-owner-{uuid4()}"
    member = uc_uid or f"fictional-member-{uuid4()}"
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    owner = _auth(_sign(owner_sub, workspace_id=str(firm_ws)))
    token = _auth(_sign(sub or member, uc_uid=member, workspace_id=str(firm_ws)))
    members = f"/api/v1/workspaces/{firm_ws}/members"
    assert client.post(members, headers=owner, json={"uc_uid": member}).status_code == 201
    assert client.delete(f"{members}/{member}", headers=owner).status_code == 200
    return firm_ws, owner, token, member


def _invite(client: Any, owner: dict[str, str], firm_ws: UUID, invitee: str) -> str:
    created = client.post(
        f"/api/v1/workspaces/{firm_ws}/invitations", headers=owner, json={"uc_uid": invitee}
    )
    assert created.status_code == 201, created.text
    return str(created.json()["invitation_token"])


async def test_removed_member_comes_back_by_a_new_invitation(
    make_client: Any, admin_conn: Any
) -> None:
    client = make_client()
    firm_ws, owner, member, member_key = await _removed_member(client, admin_conn)
    raw = _invite(client, owner, firm_ws, member_key)
    # The invitation alone changes nothing; accepting it does.
    assert client.get("/api/v1/clients", headers=member).status_code == 403
    accepted = client.post(
        f"/api/v1/workspaces/{firm_ws}/members", headers=member, json={"invitation_token": raw}
    )
    assert accepted.status_code == 201, accepted.text
    assert accepted.json() == {"uc_uid": member_key, "role": "member"}
    assert client.get("/api/v1/clients", headers=member).status_code == 200


async def test_removed_member_may_accept_an_invitation_to_another_workspace(
    make_client: Any, admin_conn: Any
) -> None:
    """Removed from their only workspace and invited to another: they get in
    there, and stay out of the first."""
    client = make_client()
    ws_a, _, member, member_key = await _removed_member(client, admin_conn)
    ws_b, owner_b = uuid4(), f"fictional-owner-{uuid4()}"
    await _seed_firm(admin_conn, owner_b, ws_b)
    raw = _invite(client, _auth(_sign(owner_b, workspace_id=str(ws_b))), ws_b, member_key)
    accepted = client.post(
        f"/api/v1/workspaces/{ws_b}/members", headers=member, json={"invitation_token": raw}
    )
    assert accepted.status_code == 201, accepted.text
    in_b = {**member, "X-Workspace-Id": str(ws_b)}
    assert client.get("/api/v1/clients", headers=in_b).status_code == 200
    assert client.get("/api/v1/clients", headers=member).status_code == 403
    assert await _tombstone(admin_conn, member_key, ws_a) is True


async def test_removed_member_gets_nothing_else_out_of_the_accept_route(
    make_client: Any, admin_conn: Any
) -> None:
    """The exempt route accepts an invitation that is theirs, and that is all:
    no add-by-uc_uid, no foreign or unknown token, no row written."""
    client = make_client()
    firm_ws, owner, member, member_key = await _removed_member(client, admin_conn)
    members = f"/api/v1/workspaces/{firm_ws}/members"
    for target in (member_key, "fictional-accomplice"):
        refused = client.post(members, headers=member, json={"uc_uid": target})
        assert refused.status_code == 403
        assert refused.json()["detail"].startswith(INACTIVE)
    unknown = client.post(members, headers=member, json={"invitation_token": "x" * 43})
    assert unknown.status_code == 400
    someone_elses = _invite(client, owner, firm_ws, f"fictional-other-{uuid4()}")
    foreign = client.post(members, headers=member, json={"invitation_token": someone_elses})
    assert foreign.status_code == 400
    assert await _tombstone(admin_conn, member_key, firm_ws) is True
    assert client.get("/api/v1/clients", headers=member).status_code == 403
    roster = client.get(members, headers=owner).json()
    assert [row["role"] for row in roster] == ["owner"]


async def test_removed_member_is_refused_on_every_other_route(
    make_client: Any, admin_conn: Any
) -> None:
    """Every route the app serves, by its own route table."""
    import re

    from app.core.auth import JWTAuthMiddleware

    client = make_client()
    firm_ws, _, member, _ = await _removed_member(client, admin_conn)
    exempt = ("POST", "/api/v1/workspaces/{workspace_id}/members")
    asked = 0
    schema = client.app.openapi()["paths"]
    for path, operations in schema.items():
        if path.startswith(JWTAuthMiddleware.SKIP_PREFIXES):
            continue
        url = re.sub(r"\{[^}]+\}", str(firm_ws), path)
        for method in (m.upper() for m in operations):
            if (method, path) == exempt:
                continue
            response = client.request(method, url, headers=member)
            assert response.status_code == 403, (method, path, response.status_code)
            if method != "HEAD":
                assert response.json()["detail"].startswith(INACTIVE), (method, path)
            asked += 1
    assert asked > 60
    # Near misses of the exempt path.
    base = f"/api/v1/workspaces/{firm_ws}/members"
    for method, url in (
        ("POST", f"{base}/"),
        ("POST", f"{base}/{firm_ws}"),
        ("POST", f"{base}%2F..%2Finvitations"),
        ("POST", f"{base}%0A"),
        ("PUT", base),
        ("POST", f"/api/v1/workspaces/x/{firm_ws}/members"),
    ):
        response = client.request(method, url, headers=member, json={"invitation_token": "x" * 43})
        assert response.status_code == 403, (method, url)
        assert response.json()["detail"].startswith(INACTIVE)


async def test_a_marked_context_is_refused_behind_the_path_check(
    make_client: Any, admin_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second layer: were the path check to let another route through, the
    dependencies every route uses still refuse a removed member."""
    from app.core import auth as authmod

    client = make_client()
    firm_ws, _, member, _ = await _removed_member(client, admin_conn)
    monkeypatch.setattr(authmod, "_may_be_invitation_accept", lambda request: True)
    for method, url, body in (
        ("GET", "/api/v1/clients", None),  # require_scopes
        ("POST", "/api/v1/clients", {"display_name": "Fictional"}),
        ("GET", "/api/v1/me", None),
        ("POST", "/api/v1/workspaces", {"name": "Fictional"}),
        ("POST", f"/api/v1/workspaces/{firm_ws}/invitations", {"uc_uid": "fictional"}),
        ("GET", "/api/v1/auth/pats", None),  # get_auth_context alone
        ("POST", "/api/v1/auth/pats", {"name": "fictional"}),
    ):
        response = client.request(method, url, headers=member, json=body)
        assert response.status_code == 403, (method, url, response.text)
        assert response.json()["detail"].startswith(INACTIVE)


async def test_an_invitation_older_than_the_removal_does_not_undo_it(
    make_client: Any, admin_conn: Any
) -> None:
    """A member keeps an unused invitation, is removed, and tries to walk back
    in with it: refused, the tombstone and the invitation stay as they were.
    A new invitation works."""
    client = make_client()
    owner_sub, member_key = f"fictional-owner-{uuid4()}", f"fictional-member-{uuid4()}"
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    owner = _auth(_sign(owner_sub, workspace_id=str(firm_ws)))
    member = _auth(_sign(member_key, workspace_id=str(firm_ws)))
    members = f"/api/v1/workspaces/{firm_ws}/members"
    first, kept = (_invite(client, owner, firm_ws, member_key) for _ in range(2))
    assert client.post(members, headers=member, json={"invitation_token": first}).status_code == 201
    assert client.delete(f"{members}/{member_key}", headers=owner).status_code == 200

    stale = client.post(members, headers=member, json={"invitation_token": kept})
    assert stale.status_code == 400, stale.text
    assert "before your removal" in stale.json()["detail"]
    assert await _tombstone(admin_conn, member_key, firm_ws) is True
    assert client.get("/api/v1/clients", headers=member).status_code == 403
    open_invitations = await admin_conn.fetchval(
        "SELECT count(*) FROM workspace_invitation "
        "WHERE workspace_id = $1 AND consumed_at IS NULL",
        str(firm_ws),
    )
    assert open_invitations == 1

    new = _invite(client, owner, firm_ws, member_key)
    assert client.post(members, headers=member, json={"invitation_token": new}).status_code == 201
    assert client.get("/api/v1/clients", headers=member).status_code == 200


async def test_an_old_invitation_to_the_other_key_does_not_undo_a_removal(
    make_client: Any, admin_conn: Any
) -> None:
    """Invited by uc_uid, added and removed by sub: the invitation is older than
    the removal and has no row of its own key to meet, yet must not bring them
    back. Also from another workspace, where the gate does not run."""
    client = make_client()
    owner_sub, sub, uid = f"fictional-owner-{uuid4()}", str(uuid4()), f"fictional-uid-{uuid4()}"
    firm_ws, other_ws = uuid4(), uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    await _seed_firm(admin_conn, f"fictional-owner-{uuid4()}", other_ws)
    owner = _auth(_sign(owner_sub, workspace_id=str(firm_ws)))
    claims = {"uc_uid": uid, "workspaces": [str(firm_ws), str(other_ws)]}
    member = _auth(_sign(sub, workspace_id=str(firm_ws), **claims))
    members = f"/api/v1/workspaces/{firm_ws}/members"
    kept = _invite(client, owner, firm_ws, uid)
    assert client.post(members, headers=owner, json={"uc_uid": sub}).status_code == 201
    assert client.delete(f"{members}/{sub}", headers=owner).status_code == 200
    for headers in (member, {**member, "X-Workspace-Id": str(other_ws)}):
        stale = client.post(members, headers=headers, json={"invitation_token": kept})
        assert stale.status_code == 400, stale.text
    assert client.get("/api/v1/clients", headers=member).status_code == 403
    assert (
        await admin_conn.fetchval(
            "SELECT count(*) FROM workspace_membership WHERE user_uc_uid = $1", uid
        )
        == 0
    )


async def test_an_invitation_of_unknown_age_does_not_undo_a_removal(
    make_client: Any, admin_conn: Any
) -> None:
    """Without its journal event the invitation's age is unknown: refused."""
    client = make_client()
    firm_ws, owner, member, member_key = await _removed_member(client, admin_conn)
    raw = _invite(client, owner, firm_ws, member_key)
    await admin_conn.execute(
        "DELETE FROM audit_journal WHERE workspace_id = $1 "
        "AND event_type = 'workspace.invitation.created'",
        str(firm_ws),
    )
    refused = client.post(
        f"/api/v1/workspaces/{firm_ws}/members", headers=member, json={"invitation_token": raw}
    )
    assert refused.status_code == 400, refused.text
    assert await _tombstone(admin_conn, member_key, firm_ws) is True


async def test_removal_that_commits_while_an_accept_waits_is_not_undone(admin_conn: Any) -> None:
    """The overlap, forced: the owner's removal holds the row, the member's
    accept of an older invitation waits for it, the removal commits. The accept
    definer then sees (and would restore) the soft-deleted row: it must be
    refused and the row must stay removed."""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.db.session import bind_session_context
    from app.services import members

    owner_sub, member_key = f"fictional-owner-{uuid4()}", f"fictional-member-{uuid4()}"
    firm_ws = uuid4()
    await _seed_firm(admin_conn, owner_sub, firm_ws)
    dsn = os.environ["TPO_TEST_DATABASE_URL"]
    engine = create_async_engine(
        dsn.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine) as db:
            await bind_session_context(db, str(firm_ws), owner_sub)
            await members.add_member(
                db, workspace_id=firm_ws, actor_uc_uid=owner_sub, member_uc_uid=member_key
            )
            kept = await members.create_invitation(
                db, workspace_id=firm_ws, actor_uc_uid=owner_sub, invitee_uc_uid=member_key
            )
            await db.commit()

        async def accept() -> None:
            async with AsyncSession(engine) as db:
                try:
                    await members.accept_invitation(
                        db,
                        workspace_id=firm_ws,
                        actor_uc_uid=member_key,
                        raw_token=str(kept["invitation_token"]),
                    )
                finally:
                    # Even a caller that swallows the refusal and commits.
                    await db.commit()

        async with AsyncSession(engine) as removing:
            await bind_session_context(removing, str(firm_ws), owner_sub)
            await removing.execute(
                text("SELECT workspace_membership_remove_member(:ws, :member)"),
                {"ws": firm_ws, "member": member_key},
            )
            accepting = asyncio.create_task(accept())
            for _ in range(100):
                waiting = await admin_conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND query LIKE '%workspace_membership_accept_invitation%'"
                )
                if waiting:
                    break
                await asyncio.sleep(0.05)
            assert waiting == 1
            await removing.commit()
        with pytest.raises(members.InvalidInvitationError, match="before your removal"):
            await accepting
        assert await _tombstone(admin_conn, member_key, firm_ws) is True
    finally:
        await engine.dispose()


async def test_readers_of_the_claims_skip_a_removed_workspace(
    make_client: Any, admin_conn: Any
) -> None:
    """Removed from A, a member of B, claims for both. From B: /me does not
    offer A, and no PAT can be minted for A (alone or beside B). A claim for C,
    where there is no row at all, stays offered and mintable."""
    client = make_client()
    ws_a, _, _, member_key = await _removed_member(client, admin_conn)
    ws_b, ws_c = uuid4(), uuid4()
    owner_b = f"fictional-owner-{uuid4()}"
    await _seed_firm(admin_conn, owner_b, ws_b)
    await _seed_firm(admin_conn, f"fictional-owner-{uuid4()}", ws_c)
    added = client.post(
        f"/api/v1/workspaces/{ws_b}/members",
        headers=_auth(_sign(owner_b, workspace_id=str(ws_b))),
        json={"uc_uid": member_key},
    )
    assert added.status_code == 201
    claims = {"workspace_id": str(ws_a), "workspaces": [str(ws_a), str(ws_b), str(ws_c)]}
    from_b = {
        **_auth(_sign(member_key, **claims)),
        "X-Workspace-Id": str(ws_b),
    }
    me = client.get("/api/v1/me", headers=from_b)
    assert me.status_code == 200, me.text
    assert set(me.json()["authorized_workspace_ids"]) == {str(ws_b), str(ws_c)}
    assert [w["workspaceId"] for w in me.json()["workspaces"]] == [str(ws_b)]
    for scope in ([ws_a], [ws_b, ws_a]):
        refused = client.post(
            "/api/v1/auth/pats",
            headers=from_b,
            json={"name": "fictional", "workspace_scope": [str(w) for w in scope]},
        )
        assert refused.status_code == 403, refused.text
        assert str(ws_a) in refused.json()["detail"]
        assert str(ws_b) not in refused.json()["detail"]
    for scope in (None, [str(ws_b)], [str(ws_c)]):
        minted = client.post(
            "/api/v1/auth/pats", headers=from_b, json={"name": "f", "workspace_scope": scope}
        )
        assert minted.status_code == 201, minted.text


async def test_no_header_and_a_removed_default_still_lists_the_others(
    make_client: Any, admin_conn: Any
) -> None:
    """The token's primary claim is A, where the owner removed them; B is theirs
    by membership alone. With no header /me and /workspaces answer with B and
    without A; nothing else moves to B on its own, and naming A is refused."""
    client = make_client()
    ws_a, owner_a, member, member_key = await _removed_member(client, admin_conn)
    for url in ("/api/v1/me", "/api/v1/workspaces"):  # nowhere else to be, yet
        refused = client.get(url, headers=member)
        assert refused.status_code == 403
        assert refused.json()["detail"].startswith(INACTIVE)

    ws_b, owner_b = uuid4(), f"fictional-owner-{uuid4()}"
    await _seed_firm(admin_conn, owner_b, ws_b)
    added = client.post(
        f"/api/v1/workspaces/{ws_b}/members",
        headers=_auth(_sign(owner_b, workspace_id=str(ws_b))),
        json={"uc_uid": member_key},
    )
    assert added.status_code == 201
    me = client.get("/api/v1/me", headers=member)
    assert me.status_code == 200, me.text
    assert me.json()["workspace_id"] == str(ws_b)
    assert me.json()["authorized_workspace_ids"] == [str(ws_b)]
    assert [(w["workspaceId"], w["isDefault"]) for w in me.json()["workspaces"]] == [
        (str(ws_b), True)
    ]
    listed = client.get("/api/v1/workspaces", headers=member)
    assert listed.status_code == 200, listed.text
    assert [w["workspaceId"] for w in listed.json()] == [str(ws_b)]

    named = {**member, "X-Workspace-Id": str(ws_a)}
    for method, url, headers, body in (
        ("GET", "/api/v1/me", named, None),
        ("GET", "/api/v1/workspaces", named, None),
        ("GET", "/api/v1/clients", member, None),
        ("POST", "/api/v1/clients", member, {"display_name": "Fictional"}),
        ("POST", "/api/v1/workspaces", member, {"name": "Fictional"}),
    ):
        refused = client.request(method, url, headers=headers, json=body)
        assert refused.status_code == 403, (method, url, refused.text)
        assert refused.json()["detail"].startswith(INACTIVE)
    # Still removed from A: the reads wrote nothing there.
    assert await _tombstone(admin_conn, member_key, ws_a) is True
    roster = client.get(f"/api/v1/workspaces/{ws_a}/members", headers=owner_a).json()
    assert [row["role"] for row in roster] == ["owner"]


async def test_no_header_finds_the_sixth_of_six_other_workspaces(
    make_client: Any, admin_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removed from the claimed A and a member of six others, each in its own
    org, with Ops-Center entitling only the sixth: /me and /workspaces open
    there. With none entitled they are refused; with one unanswered, a 503."""
    client = make_client()
    _, _, member, member_key = await _removed_member(client, admin_conn)
    others, orgs = [uuid4() for _ in range(6)], [str(uuid4()) for _ in range(6)]
    for workspace, org in zip(others, orgs, strict=True):
        await _seed_firm(admin_conn, member_key, workspace, org)
    asked: list[str] = []
    entitled: set[str] = set()
    silent: set[str] = set()

    def answer(request: httpx.Request) -> httpx.Response:
        org = request.url.params["org_id"]
        asked.append(org)
        if org in silent:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=_body(org in entitled, org))

    monkeypatch.setitem(globals(), "ENTITLED", answer)
    for path in ("/api/v1/me", "/api/v1/workspaces"):
        asked.clear()
        refused = client.get(path, headers=member)
        assert refused.status_code == 403, refused.text
        assert sorted(asked) == sorted(orgs)
        silent.add(orgs[0])
        unsure = client.get(path, headers=member)
        assert unsure.status_code == 503, unsure.text
        silent.clear()
    entitled.add(orgs[5])
    me = client.get("/api/v1/me", headers=member)
    assert me.status_code == 200, me.text
    assert me.json()["workspace_id"] == str(others[5])
    listed = client.get("/api/v1/workspaces", headers=member)
    assert listed.status_code == 200, listed.text
    assert [w["workspaceId"] for w in listed.json() if w["isDefault"]] == [str(others[5])]
    assert {w["workspaceId"] for w in listed.json()} == {str(ws) for ws in others}


async def test_mcp_tool_call_into_a_removed_workspace_is_refused_by_the_loopback(
    make_client: Any, admin_conn: Any
) -> None:
    """The MCP door entered on B (allowed) with the tool argument workspace_id=A
    (removed): the door's loopback REST call re-authenticates, and IT is
    refused. The same call aimed at B goes through, so the loopback ran."""
    import json

    client = make_client()
    ws_a, _, _, member_key = await _removed_member(client, admin_conn)
    ws_b, owner_b = uuid4(), f"fictional-owner-{uuid4()}"
    await _seed_firm(admin_conn, owner_b, ws_b)
    added = client.post(
        f"/api/v1/workspaces/{ws_b}/members",
        headers=_auth(_sign(owner_b, workspace_id=str(ws_b))),
        json={"uc_uid": member_key},
    )
    assert added.status_code == 201
    headers = {
        **_auth(_sign(member_key, workspace_id=str(ws_a))),
        "X-Workspace-Id": str(ws_b),
    }

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = client.post(
            "/api/v1/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()["result"]
        return result

    for name, body in (
        ("read_journal", {}),
        ("create_client", {"body": {"display_name": "Fictional MCP Client"}}),
    ):
        for selector in ("workspace_id", "X-Workspace-Id"):
            refused = call(name, {**body, selector: str(ws_a)})
            assert refused["isError"] is True
            error = json.loads(refused["content"][0]["text"])
            assert error["status"] == 403
            assert error["body"]["detail"].startswith(INACTIVE)
        assert call(name, {**body, "workspace_id": str(ws_b)})["isError"] is False
    rows = await admin_conn.fetch(
        "SELECT workspace_id FROM client WHERE workspace_id = ANY($1::uuid[])",
        [str(ws_a), str(ws_b)],
    )
    assert [str(r["workspace_id"]) for r in rows] == [str(ws_b)]
