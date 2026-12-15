"""TPO-REMOVE-1: an app-side removal beats a token's workspace claim.

Removal is a soft delete (workspace_membership.deleted_at set, the row kept).
The claim success path in JWTAuthMiddleware admitted a human bearer on the
workspace_id claim + the Ops-Center door alone and never read the membership
row, so a member an owner removed in the app kept full read/write while the
token carried the claim and Ops-Center still granted the app (REST door; the
MCP door re-authenticates through the same middleware).

The fix: on the claim success path, a membership row with deleted_at set under
any key the token carries (uc_uid, sub), and an active row under none -> 403
membership_inactive (the tombstone wins; no onboarding link). No row at all -> claim admission unchanged (managed access stays
Ops-Center-owned). Active row -> unchanged. A database error on the lookup
fails closed (never an admission). The lookup is not cached: it runs on every
request that reaches it, the same as today's un-cached is_workspace_member
call, and no result is stored anywhere: a removal takes effect on the next
request (0 s). The door's 60-second Ops-Center allow-cache is not involved.

Drives JWTAuthMiddleware.dispatch directly with a stub Keycloak verifier, a
fake Ops-Center (httpx.MockTransport) and a scripted tombstone answer: no
network, no database. All subjects, orgs and hosts are fictional.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from starlette.requests import Request
from starlette.responses import Response

from app.core import auth as authmod
from app.core.config import Settings
from app.integrations import control_plane
from app.services import workspaces
from app.services.workspaces import subject_keys

OPS_CENTER = "https://ops-center.example.com"
ORG_A = "11111111-2222-4333-8444-555555555555"
ORG_B = "22222222-3333-4444-8555-666666666666"
WS_A = UUID("00000000-0000-4000-8000-0000000000aa")
WS_B = UUID("00000000-0000-4000-8000-0000000000ab")
REFUSED = "Tax-Planning-Ops is not included in your plan"
INACTIVE = authmod.MEMBERSHIP_INACTIVE_DETAIL


def _body(authorized: bool, org_id: str) -> dict[str, Any]:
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


def _entitled(request: httpx.Request) -> httpx.Response:
    """Ops-Center entitles the caller in the workspace's own org (A or B)."""
    org = request.url.params.get("org_id", ORG_A)
    return httpx.Response(200, json=_body(True, org))


class _StubVerifier:
    def __init__(self, claims: dict[str, Any]) -> None:
        self.claims = claims

    async def verify(self, token: str) -> dict[str, Any]:
        del token
        return dict(self.claims)


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    getattr(control_plane, "clear_entitlement_cache", lambda: None)()


@pytest.fixture(autouse=True)
def ops_center(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _entitled(request)

    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(recording)
        return real(*args, **kwargs)

    monkeypatch.setattr(control_plane.httpx, "AsyncClient", factory)
    return seen


@pytest.fixture(autouse=True)
def bound_orgs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Server-side workspace -> org binding, stubbed: no database."""

    async def _workspace_org(workspace_id: UUID) -> UUID | None:
        if workspace_id == WS_A:
            return UUID(ORG_A)
        if workspace_id == WS_B:
            return UUID(ORG_B)
        return None

    monkeypatch.setattr(authmod, "workspace_org", _workspace_org, raising=False)


def tombstone(monkeypatch: pytest.MonkeyPatch, removed: set[tuple[str, UUID]]) -> None:
    """Script the tombstone answer: (key, workspace) pairs with a soft-deleted
    membership row. Nothing is cached: every call re-answers."""

    async def _removed(keys: tuple[str, ...], workspace_id: UUID) -> bool:
        return any((key, workspace_id) in removed for key in keys)

    monkeypatch.setattr(authmod, "membership_is_removed", _removed)


def claim_claims(sub: str, workspace: UUID) -> dict[str, Any]:
    """A human token that carries the workspace_id claim (the hole's shape)."""
    return {
        "sub": sub,
        "uc_uid": sub,
        "workspace_id": str(workspace),
        "scope": "openid taxplan:advisor",
    }


def _request(
    token: str, headers: dict[str, str] | None = None, path: str = "/api/v1/clients"
) -> Request:
    raw = [(b"authorization", f"Bearer {token}".encode())]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode(), value.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": raw,
            "server": ("localhost", 8000),
            "scheme": "http",
            "state": {},
            "client": ("127.0.0.1", 1234),
        }
    )


def _dispatch(
    claims: dict[str, Any],
    *,
    token: str = "fictional.keycloak.jwt",  # noqa: S107
    headers: dict[str, str] | None = None,
    path: str = "/api/v1/clients",
) -> tuple[Response, dict[str, Any]]:
    mw = authmod.JWTAuthMiddleware(
        app=lambda *a, **k: None,
        settings=Settings(
            ENTITLEMENT_CHECK_ENABLED=True,
            OPS_CENTER_URL=OPS_CENTER,
            STANDALONE_MODE=False,
        ),
        verifier=_StubVerifier(claims),
    )
    reached: dict[str, Any] = {}

    async def call_next(req: Request) -> Response:
        reached["ctx"] = req.state.auth_context
        return Response(status_code=200)

    return asyncio.run(mw.dispatch(_request(token, headers, path), call_next)), reached


# --- the hole: tombstone beats the claim --------------------------------------


def test_removed_member_with_claim_gets_403_membership_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member an owner removed in the app (deleted_at set) holds a token with
    the workspace_id claim and Ops-Center still grants the app: the REST door
    must refuse with 403 membership_inactive, and the route never runs (so
    neither a client read nor a client write can happen on this request)."""
    tombstone(monkeypatch, {("fictional-removed-101", WS_A)})
    resp, reached = _dispatch(claim_claims("fictional-removed-101", WS_A))
    assert resp.status_code == 403
    assert reached == {}
    body = json.loads(resp.body.decode())
    assert body["detail"] == INACTIVE
    assert body["detail"].startswith("membership_inactive")
    # Not the plan-refusal body, and no onboarding link (re-join goes through
    # the workspace owner, not plan onboarding).
    assert body["detail"] != REFUSED
    assert "onboarding_url" not in body


def test_tombstone_checked_even_with_door_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tombstone is app-side truth, not an Ops-Center decision: with the
    entitlement door OFF (today's permissive behaviour), a removed member is
    still refused — the claim alone must never admit them."""
    tombstone(monkeypatch, {("fictional-removed-102", WS_A)})
    mw = authmod.JWTAuthMiddleware(
        app=lambda *a, **k: None,
        settings=Settings(ENTITLEMENT_CHECK_ENABLED=False, STANDALONE_MODE=False),
        verifier=_StubVerifier(claim_claims("fictional-removed-102", WS_A)),
    )
    reached: dict[str, Any] = {}

    async def call_next(req: Request) -> Response:
        reached["ctx"] = req.state.auth_context
        return Response(status_code=200)

    resp = asyncio.run(mw.dispatch(_request("fictional.keycloak.jwt"), call_next))
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == INACTIVE


def test_mcp_bearer_with_claim_and_tombstone_gets_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP door: the same bearer reaches /api/v1/mcp, and tools/call
    forwards it to the loopback REST API, where this middleware refuses it.
    Driven the same way the door tests drive it: X-UC-Door: mcp on the same
    middleware, claim in the token — the refused caller never reaches a route,
    so no tool call is executed."""
    tombstone(monkeypatch, {("fictional-mcp-103", WS_A)})
    resp, reached = _dispatch(
        claim_claims("fictional-mcp-103", WS_A),
        headers={"X-UC-Door": "mcp"},
    )
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == INACTIVE


# --- no row at all: claim admission unchanged (managed access) ----------------


def test_claim_user_with_no_membership_row_is_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user with NO membership row (managed access, Ops-Center-owned) keeps
    today's claim admission: 200, the claimed workspace, entitled in its org."""
    tombstone(monkeypatch, set())
    resp, reached = _dispatch(claim_claims("fictional-managed-104", WS_A))
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == WS_A
    assert str(reached["ctx"].org_id) == ORG_A


# --- active row: unchanged ------------------------------------------------------


def test_active_member_with_claim_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member with an ACTIVE row (no tombstone) is admitted exactly as today."""
    tombstone(monkeypatch, set())
    resp, reached = _dispatch(claim_claims("fictional-active-105", WS_A))
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == WS_A


# --- re-added through the sanctioned path: 200 again ----------------------------


def test_removed_then_readded_member_is_admitted_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tombstone is live state: after the owner re-adds the member through
    the sanctioned path (admin re-add restores deleted_at to NULL, the
    0024 definer), the same claim token is admitted again. The lookup answers
    per request from the current row, so a new request sees the restored row."""
    tombstone(monkeypatch, {("fictional-flap-106", WS_A)})
    refused, _ = _dispatch(claim_claims("fictional-flap-106", WS_A))
    assert refused.status_code == 403
    # The owner re-adds (deleted_at back to NULL): the tombstone is gone.
    tombstone(monkeypatch, set())
    resp, reached = _dispatch(claim_claims("fictional-flap-106", WS_A))
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == WS_A


# --- cross-workspace: the tombstone is per workspace ----------------------------


def test_removed_from_a_still_reaches_claimed_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member removed from workspace A (tombstone on A) who is a member of B
    and carries claims for both still reaches B: the check is per
    (workspace, user), never global to the subject."""
    tombstone(monkeypatch, {("fictional-two-ws-107", WS_A)})
    claims = {
        "sub": "fictional-two-ws-107",
        "uc_uid": "fictional-two-ws-107",
        "workspace_id": str(WS_A),
        "workspaces": [{"workspaceId": str(WS_A)}, {"workspaceId": str(WS_B)}],
        "scope": "openid taxplan:advisor",
    }
    resp_a, _ = _dispatch(claims)
    assert resp_a.status_code == 403
    resp_b, reached_b = _dispatch(
        claims, headers={"X-Workspace-Id": str(WS_B)}
    )
    assert resp_b.status_code == 200
    assert reached_b["ctx"].workspace_id == WS_B
    assert str(reached_b["ctx"].org_id) == ORG_B


def test_tombstone_only_on_a_header_selected_a_is_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Header-selected workspace A (outside the claims, admitted via the
    membership fallback) is refused too when A carries the tombstone: the check
    runs on the RESOLVED workspace, whichever path admitted it."""
    tombstone(monkeypatch, {("fictional-header-108", WS_A)})

    async def _member(uc_uid: str, workspace_id: UUID) -> bool:
        return True

    monkeypatch.setattr(authmod, "is_workspace_member", _member)
    claims = {
        "sub": "fictional-header-108",
        "uc_uid": "fictional-header-108",
        "workspace_id": str(WS_B),
        "scope": "openid taxplan:advisor",
    }
    resp, reached = _dispatch(claims, headers={"X-Workspace-Id": str(WS_A)})
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == INACTIVE


# --- fail closed on a lookup error ----------------------------------------------


class _FailingSession:
    """A session whose database dies on the Nth membership read."""

    def __init__(self, fail_on: int, error: Exception) -> None:
        self.fail_on, self.error, self.reads = fail_on, error, 0

    async def __aenter__(self) -> _FailingSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, statement: Any, params: Any = None) -> list[Any]:
        if "workspace_membership" in str(statement):
            self.reads += 1
            if self.reads == self.fail_on:
                raise self.error
        return []


@pytest.mark.parametrize("fail_on", [1, 2])
@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT", {}, ConnectionRefusedError("connect")),
        ProgrammingError("SELECT", {}, Exception("permission denied")),
        SQLAlchemyTimeoutError("QueuePool limit reached"),
    ],
)
def test_membership_read_error_fails_closed(
    monkeypatch: pytest.MonkeyPatch, error: Exception, fail_on: int
) -> None:
    """A real SQLAlchemy error in the lookup, on the first key's read or only on
    the second's, driven through dispatch: it propagates (the server answers
    500, see the integration file) and the route never runs."""
    session = _FailingSession(fail_on, error)
    monkeypatch.setattr(workspaces, "async_session_maker", lambda: session)
    reached: dict[str, Any] = {}
    claims = {**claim_claims("fictional-outage-109", WS_A), "uc_uid": "fictional-uid-109"}
    with pytest.raises(type(error)):
        _, reached = _dispatch(claims)
    assert reached == {}
    assert session.reads == fail_on


SERVICE_CLAIMS: dict[str, Any] = {
    # The Keycloak client-credentials shape: client_id and the reserved name.
    "sub": "9a6f0000-0000-4000-8000-000000000111",
    "preferred_username": "service-account-fictional-m2m-client",
    "azp": "fictional-m2m-client",
    "client_id": "fictional-m2m-client",
    "workspace_id": str(WS_A),
    "scope": "openid",
}


def _without(*names: str) -> dict[str, Any]:
    return {key: value for key, value in SERVICE_CLAIMS.items() if key not in names}


def test_service_account_with_a_tombstone_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service accounts are unchanged: even when a row for its sub was removed
    in the app, a client-credentials token keeps the managed-path admission it
    has on main."""
    tombstone(monkeypatch, {(SERVICE_CLAIMS["sub"], WS_A)})
    for claims in (
        SERVICE_CLAIMS,
        # Keycloak before version 22 names the claim clientId.
        {**_without("client_id"), "clientId": "fictional-m2m-client"},
        # Keycloak lower-cases usernames; a client id may have capitals.
        {**SERVICE_CLAIMS, "client_id": "Fictional-M2M-Client"},
    ):
        resp, reached = _dispatch(claims)
        assert resp.status_code == 200, claims
        assert reached["ctx"].workspace_id == WS_A


@pytest.mark.parametrize(
    "claims",
    [
        # No uc_uid claim: the sub is the person's only key.
        {"preferred_username": "fictional.person"},
        # A person's token a service exchanged on their behalf: service azp.
        {"uc_uid": "fictional-person", "azp": "unicorn-brigade"},
        # A client_id mapped onto a login client's tokens.
        {"uc_uid": "fictional-person", "client_id": "web", "preferred_username": "ann"},
        # A person who picked the reserved username prefix.
        {"uc_uid": "fictional-person", "preferred_username": "service-account-ann"},
        {"azp": "ann", "preferred_username": "service-account-ann"},
        # A client id and no username at all (the verifier does not require
        # one), with and without the person's uc_uid, under either claim name.
        {"uc_uid": "fictional-person", "client_id": "web"},
        {"uc_uid": "fictional-person", "clientId": "web"},
        {"client_id": "web"},
        {"clientId": "web", "preferred_username": ""},
        # The reserved prefix, but not this token's client.
        {"client_id": "web", "preferred_username": "service-account-ann"},
        {"client_id": "web", "preferred_username": "service-account-web2"},
        {"client_id": "web", "preferred_username": "service-account-"},
        {"client_id": "web", "clientId": "ann", "preferred_username": "service-account-ann"},
        {"client_id": "web", "clientId": "ann", "preferred_username": "service-account-web"},
        # The exact service shape beside a person's uc_uid.
        {
            "uc_uid": "fictional-person",
            "client_id": "web",
            "preferred_username": "service-account-web",
        },
    ],
)
def test_a_person_never_passes_for_a_service_account(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]
) -> None:
    """The service-account exemption must not be reachable by a person: each of
    these tokens is a person's and the removal stops it."""
    tombstone(monkeypatch, {("fictional-person-sub", WS_A)})
    resp, reached = _dispatch(
        {
            "sub": "fictional-person-sub",
            "workspace_id": str(WS_A),
            "scope": "openid taxplan:advisor",
            **claims,
        }
    )
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == INACTIVE


@pytest.mark.parametrize("extra", [{}, {"client_id": "web"}, {"sub": "", "uc_uid": ""}])
@pytest.mark.parametrize("path", ["/api/v1/clients", "/api/v1/me"])
def test_a_person_with_no_subject_is_refused(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any], path: str
) -> None:
    """Neither uc_uid nor sub: there is nothing to look a removal up under, and
    that refuses the request instead of skipping the check. The lookup itself is
    the real one: it must not be reached (there is no database here)."""
    monkeypatch.setattr(authmod.JWTAuthMiddleware, "_entitled_org", _any_org)
    resp, reached = _dispatch(
        {"workspace_id": str(WS_A), "scope": "openid taxplan:advisor", **extra}, path=path
    )
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == "the token carries no subject"


async def _any_org(*args: Any, **kwargs: Any) -> UUID:
    return UUID(ORG_A)


# --- every key a row can be stored under ----------------------------------------


@pytest.mark.parametrize("stored_under", ["fictional-legacy-sub", "fictional-current-uid"])
def test_tombstone_under_either_key_refuses(
    monkeypatch: pytest.MonkeyPatch, stored_under: str
) -> None:
    """sub and uc_uid differ (the production shape): a tombstone stored under
    either of them refuses."""
    tombstone(monkeypatch, {(stored_under, WS_A)})
    resp, reached = _dispatch(
        {
            "sub": "fictional-legacy-sub",
            "uc_uid": "fictional-current-uid",
            "workspace_id": str(WS_A),
            "scope": "openid taxplan:advisor",
        }
    )
    assert resp.status_code == 403
    assert reached == {}


def test_subject_keys() -> None:
    assert subject_keys({"uc_uid": "u", "sub": "s"}) == ("u", "s")
    assert subject_keys({"uc_uid": "same", "sub": "same"}) == ("same",)
    assert subject_keys({"sub": "s"}) == ("s",)
    # Only a service account has no keys; a person with none is refused. An email
    # is not a key.
    assert subject_keys(SERVICE_CLAIMS) == ()
    for claims in ({}, {"email": "a@example.com"}, {"client_id": "web"}, {"uc_uid": "", "sub": ""}):
        with pytest.raises(workspaces.NoSubjectError):
            subject_keys(claims)


NOW = datetime(2026, 11, 28, tzinfo=UTC)


@pytest.mark.parametrize(
    ("rows", "removed"),
    [
        ({}, False),  # no row: managed access
        ({"u": None}, False),  # active
        ({"u": NOW}, True),  # removed
        ({"s": NOW}, True),  # removed under the other key
        ({"u": NOW, "s": NOW}, True),
        ({"u": None, "s": NOW}, False),  # old row removed, current row active
        ({"u": NOW, "s": None}, False),
    ],
)
def test_removed_means_a_tombstone_and_no_active_row_under_any_key(
    monkeypatch: pytest.MonkeyPatch, rows: dict[str, datetime | None], removed: bool
) -> None:
    async def states(
        session: Any, keys: Any, workspace_ids: Any
    ) -> dict[UUID, dict[str, Any]]:
        assert tuple(keys) == ("u", "s")
        return {WS_A: rows} if rows else {}

    monkeypatch.setattr(workspaces, "membership_states", states)
    assert asyncio.run(workspaces.membership_is_removed(("u", "s"), WS_A)) is removed


# --- no header, removed from the default: the workspace list still answers -------


def _others(
    monkeypatch: pytest.MonkeyPatch, *, removed: set[UUID], member_of: list[UUID]
) -> None:
    """A person removed from ``removed``, with active rows in ``member_of``."""

    async def _removed_ids(keys: tuple[str, ...], workspace_ids: Any) -> set[UUID]:
        return set(workspace_ids) & removed if keys else set()

    async def _is_removed(keys: tuple[str, ...], workspace_id: UUID) -> bool:
        return workspace_id in await _removed_ids(keys, {workspace_id})

    async def _active(uc_uid: str) -> list[UUID]:
        return member_of

    async def _member(uc_uid: str, workspace_id: UUID) -> bool:
        return workspace_id in member_of

    monkeypatch.setattr(authmod, "removed_workspace_ids", _removed_ids)
    monkeypatch.setattr(authmod, "membership_is_removed", _is_removed)
    monkeypatch.setattr(authmod, "active_workspace_ids", _active)
    monkeypatch.setattr(authmod, "is_workspace_member", _member)


WS_C = UUID("00000000-0000-4000-8000-0000000000ac")


@pytest.mark.parametrize("path", ["/api/v1/me", "/api/v1/workspaces"])
def test_a_removed_default_is_skipped_on_the_workspace_list_only(
    monkeypatch: pytest.MonkeyPatch, path: str, ops_center: list[httpx.Request]
) -> None:
    _others(monkeypatch, removed={WS_A}, member_of=[WS_B])
    claims = claim_claims("fictional-skip-112", WS_A)
    resp, reached = _dispatch(claims, path=path)
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == WS_B
    assert reached["ctx"].membership_removed is False
    # The door was asked about B's org and about no other.
    assert str(reached["ctx"].org_id) == ORG_B
    assert {r.url.params["org_id"] for r in ops_center} == {ORG_B}
    # The workspace is named, or the route is another one: refused, not moved.
    for headers, other in (
        ({"X-Workspace-Id": str(WS_A)}, path),
        (None, "/api/v1/clients"),
        (None, f"{path}/"),
        (None, f"{path}/{WS_A}/members"),
    ):
        refused, reached = _dispatch(claims, headers=headers, path=other)
        assert refused.status_code == 403, (headers, other)
        assert reached == {}
        assert json.loads(refused.body.decode())["detail"] == INACTIVE


def test_removed_from_every_workspace_is_refused_on_the_list_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _others(monkeypatch, removed={WS_A, WS_B}, member_of=[])
    claims = {**claim_claims("fictional-skip-113", WS_A), "workspaces": [str(WS_A), str(WS_B)]}
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == INACTIVE


def test_the_skip_lands_only_where_the_door_allows(
    monkeypatch: pytest.MonkeyPatch, ops_center: list[httpx.Request]
) -> None:
    """Claimed B comes first but Ops-Center refuses its org; C (a membership) is
    entitled. With every candidate refused the answer is the plan refusal."""
    org_c = "33333333-4444-4555-8666-777777777777"
    allowed = {org_c}

    async def _workspace_org(workspace_id: UUID) -> UUID:
        return UUID({WS_A: ORG_A, WS_B: ORG_B, WS_C: org_c}.get(workspace_id, str(workspace_id)))

    async def _answer(*, org_id: str | None, **kwargs: Any) -> str | None:
        asked.append(str(org_id))
        return org_id if org_id in allowed else None

    asked: list[str] = []
    monkeypatch.setattr(authmod, "workspace_org", _workspace_org)
    monkeypatch.setattr(authmod, "tax_ops_org", _answer)
    _others(monkeypatch, removed={WS_A}, member_of=[WS_C])
    claims = {**claim_claims("fictional-skip-114", WS_A), "workspaces": [str(WS_A), str(WS_B)]}
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == WS_C
    assert ORG_A not in asked

    allowed.clear()
    asked.clear()
    _others(monkeypatch, removed={WS_A}, member_of=[UUID(int=n) for n in range(1, 40)])
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert resp.status_code == 403
    assert reached == {}
    assert json.loads(resp.body.decode())["detail"] == REFUSED
    # Nobody is refused by a cap: each of the 40 was asked, once.
    assert len(asked) == len(set(asked)) == 40


LIST_PATHS = ["/api/v1/me", "/api/v1/workspaces"]
REAL_CLIENT = httpx.AsyncClient  # before any fixture replaces it
SIX = [UUID(int=n) for n in range(1, 7)]
UNANSWERED = authmod.ENTITLEMENT_UNANSWERED_DETAIL


class _Door:
    """A scripted Ops-Center for the workspaces of ``SIX`` (each its own org):
    yes, no, hang (no answer for 20 s), a failure, or (yes/no, after this many
    seconds). Asked through the real ``tax_ops_org``."""

    def __init__(self, script: dict[int, Any]) -> None:
        self.script = script
        self.asked: list[int] = []
        self.in_flight = self.most_in_flight = self.cancelled = 0

    async def answer(self, request: httpx.Request) -> httpx.Response:
        org = request.url.params["org_id"]
        number = UUID(org).int
        self.asked.append(number)
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            verdict = self.script.get(number, "no")
            if isinstance(verdict, tuple):
                await asyncio.sleep(verdict[1])
                verdict = verdict[0]
            else:
                await asyncio.sleep(0)
            if verdict == "hang":
                await asyncio.sleep(20)
            if isinstance(verdict, Exception):
                raise verdict
            if isinstance(verdict, httpx.Response):
                return verdict
            return httpx.Response(200, json=_body(verdict == "yes", org))
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1


def _six(
    monkeypatch: pytest.MonkeyPatch,
    script: dict[int, Any],
    *,
    deadline: float | None = None,
    member_of: list[UUID] = SIX,
) -> tuple[_Door, dict[str, Any]]:
    """A person removed from their default A, a member of six other workspaces."""
    door = _Door(script)

    async def _workspace_org(workspace_id: UUID) -> UUID:
        return workspace_id

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(door.answer)
        return REAL_CLIENT(*args, **kwargs)

    monkeypatch.setattr(control_plane.httpx, "AsyncClient", factory)
    monkeypatch.setattr(authmod, "workspace_org", _workspace_org)
    if deadline is not None:
        monkeypatch.setattr(authmod, "_OTHER_WORKSPACES_DEADLINE_SECONDS", deadline)
    _others(monkeypatch, removed={WS_A}, member_of=member_of)
    return door, claim_claims("fictional-six-115", WS_A)


def _detail(resp: Response) -> str:
    return str(json.loads(bytes(resp.body).decode())["detail"])


@pytest.mark.parametrize("path", LIST_PATHS)
def test_entitlement_on_the_sixth_of_six_is_found(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    door, claims = _six(monkeypatch, {6: "yes"})
    resp, reached = _dispatch(claims, path=path)
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == SIX[5]
    assert reached["ctx"].org_id == SIX[5]
    # Each asked once: the yes is in the door's cache when the same path a
    # header selection takes asks again.
    assert sorted(door.asked) == [1, 2, 3, 4, 5, 6]
    # A refusal is never cached: the next request asks the other five again.
    resp, _ = _dispatch(claims, path=path)
    assert resp.status_code == 200
    assert sorted(door.asked) == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6]


@pytest.mark.parametrize("path", LIST_PATHS)
def test_403_only_when_every_candidate_was_answered_no(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    door, claims = _six(monkeypatch, {})
    resp, reached = _dispatch(claims, path=path)
    assert (resp.status_code, _detail(resp)) == (403, REFUSED)
    assert reached == {}
    assert sorted(door.asked) == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("path", LIST_PATHS)
@pytest.mark.parametrize("hung", [1, 6])
def test_running_out_of_time_is_a_503_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch, path: str, hung: int
) -> None:
    door, claims = _six(monkeypatch, {hung: "hang"}, deadline=0.5)
    started = time.monotonic()
    resp, reached = _dispatch(claims, path=path)
    assert time.monotonic() - started < 3
    assert (resp.status_code, _detail(resp)) == (503, UNANSWERED)
    assert reached == {}
    # The question nobody waits for any more was called off.
    assert (door.cancelled, door.in_flight) == (1, 0)


def test_the_deadline_covers_all_candidates_together_not_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forty slow candidates of 0.3 s, four at a time, is 3 s of questions: a
    0.4 s total stops them, and the ones never asked are not a no."""
    many = [UUID(int=n) for n in range(1, 41)]
    door, claims = _six(
        monkeypatch, dict.fromkeys(range(1, 41), ("no", 0.3)), deadline=0.4, member_of=many
    )
    started = time.monotonic()
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert time.monotonic() - started < 2
    assert (resp.status_code, _detail(resp)) == (503, UNANSWERED)
    assert reached == {}
    assert len(door.asked) < 40
    assert door.most_in_flight == authmod._OTHER_WORKSPACES_AT_A_TIME == 4


def test_the_real_deadline_is_about_five_seconds() -> None:
    assert 3 < authmod._OTHER_WORKSPACES_DEADLINE_SECONDS <= 6


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(429),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"authorized": "yes"}),
        httpx.Response(200, json={"authorized": True, "org_id": None}),
    ],
)
def test_a_failed_question_is_not_a_no(
    monkeypatch: pytest.MonkeyPatch, failure: Any
) -> None:
    """Five answered no and one got no answer: not every candidate said no."""
    _, claims = _six(monkeypatch, {3: failure})
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert (resp.status_code, _detail(resp)) == (503, UNANSWERED)
    assert reached == {}
    # A workspace named by the request takes the same 503 as the list path:
    # an unanswered question is retryable, never a refusal (TPO-ERRMASK-FIX-1a).
    named, reached = _dispatch(
        claims, path="/api/v1/me", headers={"X-Workspace-Id": str(SIX[2])}
    )
    assert (named.status_code, _detail(named)) == (503, UNANSWERED)
    assert reached == {}


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_a_refusing_status_is_a_no(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    _, claims = _six(monkeypatch, {3: httpx.Response(status_code)})
    resp, _ = _dispatch(claims, path="/api/v1/me")
    assert (resp.status_code, _detail(resp)) == (403, REFUSED)


@pytest.mark.parametrize(
    ("script", "chosen"),
    [
        # The order decides, not who answers first.
        ({2: ("yes", 0.1), 5: "yes"}, 2),
        # No answer from an earlier one does not hide a later yes.
        ({1: httpx.Response(503), 4: "yes"}, 4),
        # Nor does one that never answers, when the time is up.
        ({1: "hang", 6: "yes"}, 6),
    ],
)
def test_which_workspace_is_chosen(
    monkeypatch: pytest.MonkeyPatch, script: dict[int, Any], chosen: int
) -> None:
    door, claims = _six(monkeypatch, script, deadline=1.0)
    resp, reached = _dispatch(claims, path="/api/v1/workspaces")
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == UUID(int=chosen)
    assert door.in_flight == 0


def test_a_yes_stops_the_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first in order says yes: the hung ones are called off, the ones still
    queued are never asked, and nobody waits for the deadline."""
    many = [UUID(int=n) for n in range(1, 41)]
    script: dict[int, Any] = dict.fromkeys(range(2, 41), "hang")
    door, claims = _six(monkeypatch, {**script, 1: "yes"}, deadline=30, member_of=many)
    still_asking: list[int] = []

    async def _member(uc_uid: str, workspace_id: UUID) -> bool:
        still_asking.append(door.in_flight)
        return True

    monkeypatch.setattr(authmod, "is_workspace_member", _member)
    started = time.monotonic()
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert time.monotonic() - started < 5
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == many[0]
    assert len(door.asked) <= 1 + authmod._OTHER_WORKSPACES_AT_A_TIME
    # Called off and wound down before the request goes on, not some time later.
    assert still_asking == [0]


def test_a_question_that_will_not_be_called_off_does_not_hold_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, claims = _six(monkeypatch, {}, deadline=0.3)
    monkeypatch.setattr(authmod, "_OTHER_WORKSPACES_CANCEL_SECONDS", 0.3)

    async def _stuck(workspace_id: UUID) -> UUID:
        if workspace_id == SIX[2]:
            try:
                await asyncio.sleep(20)
            except asyncio.CancelledError:
                await asyncio.sleep(10)
        return workspace_id

    monkeypatch.setattr(authmod, "workspace_org", _stuck)
    started = time.monotonic()
    resp, reached = _dispatch(claims, path="/api/v1/me")
    assert time.monotonic() - started < 5
    assert (resp.status_code, _detail(resp)) == (503, UNANSWERED)
    assert reached == {}


def test_a_database_error_while_choosing_is_not_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    """It propagates (a 500), as it does for a workspace the request names."""
    _, claims = _six(monkeypatch, {})

    async def _broken(workspace_id: UUID) -> UUID:
        if workspace_id == SIX[4]:
            raise OperationalError("SELECT", {}, ConnectionRefusedError("connect"))
        return workspace_id

    monkeypatch.setattr(authmod, "workspace_org", _broken)
    with pytest.raises(OperationalError):
        _dispatch(claims, path="/api/v1/me")


# --- no per-request cache: a removal is seen on the very next request ----------


def test_no_cache_keeps_a_removed_member_out(
    monkeypatch: pytest.MonkeyPatch, ops_center: list[httpx.Request]
) -> None:
    """No cache keeps a removed member in: the first request is admitted, the
    owner removes the member, and the very next request with the SAME bearer is
    refused (0 s). The lookup answers every request fresh, and the door's
    60-second Ops-Center allow-cache has no say in it."""
    calls: list[tuple[tuple[str, ...], UUID]] = []

    def install(removed: set[tuple[str, UUID]]) -> None:
        async def _removed(keys: tuple[str, ...], workspace_id: UUID) -> bool:
            calls.append((keys, workspace_id))
            return any((key, workspace_id) in removed for key in keys)

        monkeypatch.setattr(authmod, "membership_is_removed", _removed)

    install(set())
    ok, reached_ok = _dispatch(claim_claims("fictional-cache-110", WS_A))
    assert ok.status_code == 200
    assert reached_ok["ctx"].workspace_id == WS_A
    # The owner removes the member (tombstone appears).
    install({("fictional-cache-110", WS_A)})
    refused, _ = _dispatch(claim_claims("fictional-cache-110", WS_A))
    assert refused.status_code == 403
    # The lookup ran on BOTH requests: nothing was memoized away.
    assert calls == [
        (("fictional-cache-110",), WS_A),
        (("fictional-cache-110",), WS_A),
    ]
    # The door's allow-cache answered the second request (one Ops-Center call
    # for two requests) and could not keep the removed caller in.
    assert len(ops_center) == 1
