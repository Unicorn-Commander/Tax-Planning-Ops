"""TPO-REMOVE-1: an app-side removal beats a token's workspace claim.

Removal is a soft delete (workspace_membership.deleted_at set, the row kept).
The claim success path in JWTAuthMiddleware admitted a human bearer on the
workspace_id claim + the Ops-Center door alone and never read the membership
row, so a member an owner removed in the app kept full read/write while the
token carried the claim and Ops-Center still granted the app (REST door; the
MCP door re-authenticates through the same middleware).

The fix: on the claim success path, a (workspace, user) membership row with
deleted_at set -> 403 membership_inactive (the tombstone wins; no onboarding
link). No row at all -> claim admission unchanged (managed access stays
Ops-Center-owned). Active row -> unchanged. A database error on the lookup
fails closed (never an admission). The lookup is not cached: it runs on every
request that reaches it, the same as today's un-cached is_workspace_member
call, and no positive result is stored anywhere (the only auth-side cache is
the door's 60-second Ops-Center allow-cache, which this check supersedes).

Drives JWTAuthMiddleware.dispatch directly with a stub Keycloak verifier, a
fake Ops-Center (httpx.MockTransport) and a scripted tombstone answer: no
network, no database. All subjects, orgs and hosts are fictional.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException, status
from starlette.requests import Request
from starlette.responses import Response

from app.core import auth as authmod
from app.core.config import Settings
from app.integrations import control_plane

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
    """Script the claim-path tombstone answer: (uc_uid, workspace) pairs with a
    soft-deleted membership row. Nothing is cached — every call re-answers."""

    async def _removed(uc_uid: str, workspace_id: UUID) -> bool:
        return (uc_uid, workspace_id) in removed

    monkeypatch.setattr(authmod, "membership_is_removed", _removed)


def claim_claims(sub: str, workspace: UUID) -> dict[str, Any]:
    """A human token that carries the workspace_id claim (the hole's shape)."""
    return {
        "sub": sub,
        "uc_uid": sub,
        "workspace_id": str(workspace),
        "scope": "openid taxplan:advisor",
    }


def _request(token: str, headers: dict[str, str] | None = None) -> Request:
    raw = [(b"authorization", f"Bearer {token}".encode())]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode(), value.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/clients",
            "raw_path": b"/api/v1/clients",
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

    return asyncio.run(mw.dispatch(_request(token, headers), call_next)), reached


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
    """The tombstone is app-side truth, not an Ops-Centent decision: with the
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


def test_membership_read_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database error on the tombstone read must never become an admission:
    the exception propagates, the request is refused, the route never runs."""

    async def _boom(uc_uid: str, workspace_id: UUID) -> bool:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="membership lookup unavailable",
        )

    monkeypatch.setattr(authmod, "membership_is_removed", _boom)
    resp, reached = _dispatch(claim_claims("fictional-outage-109", WS_A))
    # The lookup's error is refused as a 503 by the middleware: what matters is
    # that the request is NOT admitted — the route never runs. Fail closed,
    # never an admission.
    assert resp.status_code == 503
    assert reached == {}


def test_service_token_with_claim_keeps_managed_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service accounts and PATs are unchanged: a service token with a
    workspace claim keeps today's managed-path admission (the tombstone lookup
    runs and answers 'not removed' — as in production, where a service
    account's sub can hold no membership row)."""
    tombstone(monkeypatch, set())
    claims = {
        "sub": "service-account-fictional-m2m",
        "client_id": "fictional-m2m-client",
        "workspace_id": str(WS_A),
        "scope": "openid",
    }
    resp, reached = _dispatch(claims)
    assert resp.status_code == 200
    assert reached["ctx"].workspace_id == WS_A


# --- no per-request cache: a removal is seen on the very next request ----------


def test_no_cache_keeps_a_removed_member_out(
    monkeypatch: pytest.MonkeyPatch, ops_center: list[httpx.Request]
) -> None:
    """No auth-side cache may keep a removed member in: the first request is
    admitted (active row) and CACHED nothing; the owner removes the member;
    the very next request with the SAME bearer is refused. The only auth-side
    cache is the door's 60-second Ops-Center allow-cache (the removal takes
    effect within that same 60 s, the instant the door stops covering the
    caller), and the tombstone lookup itself answers every request fresh — the
    second request must re-answer the lookup (no memoized 'active' result)."""
    calls: list[tuple[str, UUID]] = []

    def install(removed: set[tuple[str, UUID]]) -> None:
        async def _removed(uc_uid: str, workspace_id: UUID) -> bool:
            calls.append((uc_uid, workspace_id))
            return (uc_uid, workspace_id) in removed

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
        ("fictional-cache-110", WS_A),
        ("fictional-cache-110", WS_A),
    ]
    # And the door's own allow-cache was not what kept the caller in: the
    # second request is refused despite the first request's positive answer
    # still being inside the door's 60-second window.
    assert len(ops_center) >= 1
