from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable, Iterable
from typing import Any
from uuid import UUID, uuid5

from fastapi import HTTPException, Request, status
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

from app.core.config import Settings, get_settings
from app.core.request_context import current_door, normalize_door
from app.db.session import async_session_maker
from app.integrations.control_plane import EntitlementUnansweredError, tax_ops_org
from app.integrations.keycloak import KeycloakVerifier
from app.oauth_discovery import (
    MCP_OWN_SCOPE,
    bearer_token_present,
    is_mcp_path,
    mcp_own_scope_mode,
    mcp_www_authenticate,
)
from app.schemas.auth import MEMBERSHIP_INACTIVE_DETAIL, AuthContext
from app.security.pat import (
    find_active_pat_by_token,
    looks_like_pat,
    touch_last_used,
)
from app.services.workspaces import (
    SERVICE_ACCOUNT_USERNAME_PREFIX,
    NoSubjectError,
    active_workspace_ids,
    claimed_client_ids,
    is_workspace_member,
    membership_is_removed,
    removed_workspace_ids,
    subject_keys,
    workspace_org,
)

logger = logging.getLogger("tax_planning_ops.entitlement")

DOOR_HEADER = "X-UC-Door"

WORKSPACE_HEADER = "X-Workspace-Id"

# Stable namespace for deriving a self-serve workspace from a user's subject.
# A UC user with no explicit workspace claim becomes the advisor of their OWN
# deterministic workspace (uuid5 of `sub`) — auto-provisioned by ensure_workspace
# and isolated by RLS. This is what makes the suite SSO genuinely multi-user:
# any authenticated UC user can transact in their own isolated tenant without an
# out-of-band provisioning step, while managed/firm workspaces still require an
# explicitly granted workspace_id + taxplan role.
_SELF_SERVE_WS_NAMESPACE = UUID("d5f7e2a0-7c3b-4e6a-9f1d-7461782d706c")
# Baseline scope a self-serve user holds WITHIN their own derived workspace.
_SELF_SERVE_SCOPES = frozenset({"taxplan:advisor"})

# 403 body for a caller whose Ops-Center org lacks tax_ops_access.
NOT_ENTITLED_DETAIL = "Tax-Planning-Ops is not included in your plan"

# The one request a removed member may still make (TPO-REMOVE-1): the POST that
# accepts a new invitation, the sanctioned way back in. The path alone cannot
# tell it from add-by-uc_uid, so the context is marked membership_removed and
# only that route's own dependencies let a marked context through, and only for
# the invitation body.
_INVITATION_ACCEPT_PATH = re.compile(r"/api/v1/workspaces/[0-9a-fA-F-]{36}/members")

# The reads that tell a person which workspaces they have. When the default one
# is closed to them the door is asked about EVERY other one, this many at a time
# and for this long in total; running out of time is a 503, never a refusal.
_OWN_WORKSPACES_PATHS = frozenset({"/api/v1/me", "/api/v1/workspaces"})
_OTHER_WORKSPACES_AT_A_TIME = 4
_OTHER_WORKSPACES_DEADLINE_SECONDS = 5.0
# How long the questions no longer needed get to wind down.
_OTHER_WORKSPACES_CANCEL_SECONDS = 1.0

# 503 body when a workspace could not be chosen because Ops-Center did not answer.
ENTITLEMENT_UNANSWERED_DETAIL = (
    "could not check which of your workspaces include Tax-Planning-Ops; try again"
)

# 403 body for a verified token with NO end-user identity (a service/M2M
# principal) that tried to enter the self-serve path (TPO-MACH-1). Same
# {"detail": ...} shape as the app's other middleware 403s, plus an
# onboarding link so the caller's operator learns how to get a real tenant.
NO_USER_PRINCIPAL_DETAIL = (
    "self-serve provisioning requires an end-user token; "
    "machine (service) tokens cannot provision a tenant"
)
# Onboarding link for that 403, from the environment with a safe default.
ONBOARDING_URL_ENV = "TPO_ONBOARDING_URL"
ONBOARDING_URL_DEFAULT = "https://unicorncommander.ai"


class SelfServeMachineHTTPException(HTTPException):
    """403 for a non-user principal on the self-serve path, carrying the
    onboarding link the middleware adds to the JSON body."""

    def __init__(self, detail: str, onboarding_url: str) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        self.onboarding_url = onboarding_url


class McpOwnScopeHTTPException(HTTPException):
    """401 for a sign-in token without ``mcp-tax-planning-ops`` at the MCP door
    in enforce mode (TPO-OA1-OWN-SCOPE-1). The middleware turns these two
    attributes into ``error=\"insufficient_scope\"`` plus ``scope=`` on the
    same WWW-Authenticate challenge the door already sends for a bad audience."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="insufficient scope"
        )
        self.challenge_error = "insufficient_scope"
        self.challenge_scope = MCP_OWN_SCOPE


def _scopes_from_claims(claims: dict[str, Any]) -> set[str]:
    scopes = set(str(claims.get("scope", "")).split())
    realm_access = claims.get("realm_access") or {}
    scopes.update(str(role) for role in realm_access.get("roles", []))
    resource_access = claims.get("resource_access") or {}
    for access in resource_access.values():
        scopes.update(str(role) for role in access.get("roles", []))
    return scopes


def _claim_workspace_ids(claims: dict[str, Any]) -> tuple[UUID | None, set[UUID]]:
    """Return (primary, all-authorized). Primary = the token's `workspace_id`/
    `tenant_id` claim, used as the deterministic default when no header is sent
    (a set's iteration order is not stable, which previously made the default
    workspace effectively random for multi-workspace users)."""
    ids: set[UUID] = set()
    primary: UUID | None = None
    for key in ("workspace_id", "tenant_id"):
        value = claims.get(key)
        if value:
            parsed = UUID(str(value))
            if primary is None:
                primary = parsed
            ids.add(parsed)
    for item in claims.get("workspaces") or claims.get("tenants") or []:
        if isinstance(item, dict):
            value = item.get("workspaceId") or item.get("workspace_id") or item.get("id")
        else:
            value = item
        if value:
            ids.add(UUID(str(value)))
    return primary, ids


def derive_self_serve_workspace(claims: dict[str, Any]) -> UUID | None:
    """The deterministic own-workspace a token self-serves into, or None.

    Returns None when the token carries an explicit workspace claim (a managed
    or firm workspace) — those still require an explicitly granted role. When
    there is NO workspace claim, any authenticated subject gets their own
    `uuid5(sub)` workspace (stable, unique, RLS-isolated, auto-provisioned)."""
    _, authorized = _claim_workspace_ids(claims)
    if authorized:
        return None
    sub = claims.get("sub")
    return uuid5(_SELF_SERVE_WS_NAMESPACE, str(sub)) if sub else None


def resolve_workspace_id(
    claims: dict[str, Any], header_workspace_id: str | None
) -> tuple[UUID, set[UUID]]:
    primary, authorized = _claim_workspace_ids(claims)
    if not authorized:
        derived = derive_self_serve_workspace(claims)
        if derived is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="workspace claim missing",
            )
        primary, authorized = derived, {derived}
    if header_workspace_id:
        selected = UUID(str(header_workspace_id))
    else:
        selected = primary or sorted(authorized, key=str)[0]
    if selected not in authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="workspace selector is not authorized for this token",
        )
    return selected, authorized


def _target_workspace(claims: dict[str, Any], header_ws: str | None) -> UUID | None:
    """The workspace this request would enter (header, else the claim's primary,
    else the self-serve derivation): the same pick as resolve_workspace_id,
    before it is authorized. None when there is none or the header is not a uuid."""
    if header_ws:
        try:
            return UUID(str(header_ws))
        except ValueError:
            return None
    primary, authorized = _claim_workspace_ids(claims)
    if authorized:
        return primary or sorted(authorized, key=str)[0]
    return derive_self_serve_workspace(claims)


def _person_keys(claims: dict[str, Any]) -> tuple[str, ...]:
    """``subject_keys`` for the removal check; a token with no subject is
    refused here rather than checked against nothing (TPO-REMOVE-1)."""
    try:
        return subject_keys(claims)
    except NoSubjectError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc


async def _touch_pat_last_used(pat_id: UUID) -> None:
    """Best-effort last_used_at bump in its own committed session. Fire-and-
    forget: a failure (including the commit of the bump) is logged with the
    pat id prefix and the exception class only, then swallowed, so auth is
    never blocked on telemetry (TPO-TX-P3-1)."""
    try:
        async with async_session_maker() as session:
            await touch_last_used(session, pat_id)
            await session.commit()
    except Exception as exc:
        logger.warning(
            "pat last_used_at bump failed: pat_id=%s error=%s",
            str(pat_id)[:8],
            type(exc).__name__,
        )


class JWTAuthMiddleware(BaseHTTPMiddleware):
    SKIP_PREFIXES = (
        "/docs",
        "/openapi.json",
        "/redoc",
        "/livez",
        "/api/v1/livez",
        "/api/v1/auth/keycloak",
        # The refresh token IS the credential here; this path mints a new access
        # token precisely when the old one has expired, so it can't require a
        # valid bearer.
        "/api/v1/auth/refresh",
        # RFC 9728 metadata is public. A bearer must not be required, and a
        # rejected bearer must not turn discovery into a 401.
        "/.well-known/oauth-protected-resource",
    )

    def __init__(
        self,
        app: Any,
        settings: Settings,
        verifier: KeycloakVerifier | None = None,
    ) -> None:
        super().__init__(app)
        self.settings = settings
        self.verifier = verifier or KeycloakVerifier(settings)

    async def _entitled_org(
        self,
        claims: dict[str, Any],
        target: UUID | None,
        bearer: str,
        *,
        raise_unanswered: bool = False,
    ) -> UUID | None:
        """The org that entitles this caller to the workspace being entered.

        The org is the workspace's own, read server-side (workspaces.org_id),
        never a request value: a caller entitled in org A who holds a claim,
        header or membership for org B's workspace is asked about B, and only
        an answer for exactly B lets them in. The one unbound case allowed is
        the caller's OWN self-serve workspace: it is bound (by get_tenant_db)
        to the org Ops-Center answers for the caller. Any other workspace
        without a bound org is refused (fail closed)."""
        if not bearer:
            # A PAT (or anything without a user bearer): nothing Ops-Center can
            # verify, so refuse before touching the database.
            logger.warning("tax_ops_access refused: no user bearer to present")
            return None
        if target is None:
            logger.warning("tax_ops_access refused: no workspace to enter")
            return None
        bound = await workspace_org(target)
        if bound is None and target != derive_self_serve_workspace(claims):
            logger.warning("tax_ops_access refused: workspace has no bound org")
            return None
        answered = await tax_ops_org(
            bearer=bearer,
            sub=str(claims.get("sub") or ""),
            settings=self.settings,
            org_id=str(bound) if bound else None,
            raise_unanswered=raise_unanswered,
        )
        return UUID(answered) if answered else None

    async def _other_workspace(
        self, claims: dict[str, Any], uc_uid: str, bearer: str
    ) -> UUID:
        """The workspace a person removed from their default one enters instead,
        for the two reads that tell them where they still belong: a claimed
        workspace first, else one of their memberships, never one they were
        removed from, and the first the door allows. 403 when it allows none.

        This only CHOOSES: the caller feeds the answer through the same path a
        header selection takes, and that path admits or refuses it."""
        _, claimed = _claim_workspace_ids(claims)
        members = await active_workspace_ids(uc_uid)
        candidates = list(dict.fromkeys([*sorted(claimed, key=str), *members]))
        removed = await removed_workspace_ids(_person_keys(claims), candidates)
        kept = [ws for ws in candidates if ws not in removed]
        if not kept:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=MEMBERSHIP_INACTIVE_DETAIL
            )
        if not self.settings.ENTITLEMENT_CHECK_ENABLED:
            return kept[0]
        return await self._first_entitled(claims, kept, bearer)

    async def _first_entitled(
        self, claims: dict[str, Any], candidates: list[UUID], bearer: str
    ) -> UUID:
        """The first of ``candidates``, in their order (so /me and /workspaces
        pick the same one), that the door allows. Every candidate is asked, a few
        at a time; a later one's yes is taken only once each earlier one has
        answered or run out of time. 403 only when EVERY one was answered no; a
        candidate with no answer by the deadline (or whose call failed) makes it
        a 503, which the caller may retry. Nothing is cached here."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _OTHER_WORKSPACES_DEADLINE_SECONDS
        slots = asyncio.Semaphore(_OTHER_WORKSPACES_AT_A_TIME)

        async def allowed(workspace_id: UUID) -> bool | None:
            async with slots:
                try:
                    org = await self._entitled_org(
                        claims, workspace_id, bearer, raise_unanswered=True
                    )
                except EntitlementUnansweredError:
                    return None
            return org is not None

        tasks = [asyncio.create_task(allowed(ws)) for ws in candidates]
        unanswered = False
        try:
            for workspace_id, task in zip(candidates, tasks, strict=True):
                await asyncio.wait((task,), timeout=max(0.0, deadline - loop.time()))
                answer = task.result() if task.done() else None
                if answer:
                    return workspace_id
                unanswered = unanswered or answer is None
        finally:
            for task in tasks:
                task.cancel()
            winding_down = asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.wait((winding_down,), timeout=_OTHER_WORKSPACES_CANCEL_SECONDS)
        if unanswered:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=ENTITLEMENT_UNANSWERED_DETAIL,
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=NOT_ENTITLED_DETAIL
        )

    def _check_mcp_own_scope(self, request: Request, claims: dict[str, Any]) -> None:
        """TPO-OA1-OWN-SCOPE-1: the MCP door, realm (Keycloak) sign-in tokens
        only: the space-separated ``scope`` claim must contain the app's own
        ``mcp-tax-planning-ops``. Only a service-account token per
        ``is_oa1_service_account_token`` (seat CLFT-1217A-410 item 3) is
        exempt, never narrowed by an app setting or client list; this half has
        no token-exchange (``act``) skip, so an exchanged token is a person
        here. Every realm token at the door without the own scope writes ONE
        line per request at INFO carrying the token CLASS only (person |
        service — never an azp, client id, user id, email or the token). Mode
        log: the person line says the token would be refused under enforce,
        and it is accepted exactly as today. Mode enforce: a person token
        without it is refused with the door's 401 challenge,
        error=insufficient_scope, scope=mcp-tax-planning-ops, and the refusal
        line says class person. PAT callers never reach here (separate
        branch), every non-MCP route is untouched, and the verifier's audience
        check is separate and unchanged."""
        if not is_mcp_path(request.url.path):
            return
        settings = get_settings()
        if settings.STANDALONE_MODE:
            return
        mode = mcp_own_scope_mode(settings)
        if mode == "off":
            return
        scopes = set(str(claims.get("scope", "")).split())
        if MCP_OWN_SCOPE in scopes:
            return
        if is_oa1_service_account_token(claims):
            if mode == "log":
                logger.info(
                    "mcp-own-scope: class=service token without %s at the MCP "
                    "door: exempt (TPO-OA1-OWN-SCOPE-1)",
                    MCP_OWN_SCOPE,
                )
            return
        if mode == "enforce":
            logger.info(
                "mcp-own-scope: class=person token without %s at the MCP door: "
                "refused (TPO-OA1-OWN-SCOPE-1)",
                MCP_OWN_SCOPE,
            )
            raise McpOwnScopeHTTPException()
        logger.info(
            "mcp-own-scope: class=person token without %s at the MCP door: "
            "accepted, would be refused under enforce (TPO-OA1-OWN-SCOPE-1)",
            MCP_OWN_SCOPE,
        )

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # Stamp which door this request came through (GUI / Console / MCP / API)
        # so audit events carry it as provenance and door-usage stats can count it.
        # TPO-CONFIG-F6: the client's X-UC-Door header is audit text only; it
        # must not relabel a request the server can classify on its own. A
        # browser from our frontend origin is the GUI (no custom cross-origin
        # header, and so no CORS-preflight change, needed), the MCP path is
        # the MCP door, whatever the caller claims. Only a request with no
        # browser signal at all (a server-side caller: the MCP doors'
        # loopback) takes the header as its audit label.
        raw = request.headers.get("origin") or request.headers.get("referer") or ""
        door: str | None = None
        if raw:
            origin = raw.rstrip("/")
            allowed = [o.rstrip("/") for o in self.settings.CORS_ORIGINS]
            if origin and any(origin.startswith(o) for o in allowed):
                door = "gui"
        elif is_mcp_path(request.url.path):
            door = "mcp"
        else:
            door = request.headers.get(DOOR_HEADER)
        current_door.set(normalize_door(door))
        if request.method == "OPTIONS" or request.url.path.startswith(self.SKIP_PREFIXES):
            return await call_next(request)
        # HTTPException raised inside BaseHTTPMiddleware bypasses FastAPI's
        # exception handlers (it would surface as a 500), so translate to a
        # JSON response here.
        try:
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="missing bearer token",
                )
            token = auth_header.removeprefix("Bearer ").strip()
            if looks_like_pat(token):
                # Durable-token path: a `tpo_pat_*` bearer authenticates WITHOUT
                # a Keycloak round-trip. A token of this shape is unambiguously a
                # PAT, so a lookup miss 401s here (no fall-through to Keycloak).
                async with async_session_maker() as session:
                    pat = await find_active_pat_by_token(session, token)
                if pat is None:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="invalid or revoked token",
                    )
                owner = pat.owner_uc_uid
                # Synthesize minimal claims so the SAME downstream flow
                # (resolve_workspace_id + _scopes_from_claims + self-serve) fences a
                # PAT caller identically to a browser. The entitlement differs: see below.
                claims: dict[str, Any] = {
                    "sub": owner,
                    "uc_uid": owner,
                    "scope": " ".join(pat.scopes),
                }
                if pat.workspace_scope:
                    # An explicit workspace claim => managed (non-self-serve)
                    # path, exactly like a Keycloak token carrying workspace_id.
                    # Claim EVERY declared workspace, not just [0]: the fence
                    # below authorizes the selected workspace against the full
                    # declared set (TPO-CLIENT-1).
                    claims["workspace_id"] = str(pat.workspace_scope[0])
                    claims["workspaces"] = [
                        {"workspaceId": str(w)} for w in pat.workspace_scope
                    ]
                # Let the mint endpoint 403 a PAT-mints-PAT attempt.
                request.state.auth_via_pat = True
                # Fire-and-forget last_used bump; never block auth on it.
                asyncio.create_task(_touch_pat_last_used(pat.id))
                # A PAT is our own credential: never send it to Ops-Center.
                # With the check on, a PAT caller has no user bearer to present
                # and is refused (fail closed).
                user_bearer = ""
                # TPO-CLIENT-1: a PAT must reach only the workspaces its row
                # declares. An empty/missing declared scope is refused up front
                # (fail closed): without it the claim synthesis below would
                # self-serve into the owner's derived workspace, which is not
                # a declared entry.
                if not pat.workspace_scope:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="workspace selector is not authorized for this token",
                    )
                # All declared entries fence the selection below; the owner's
                # other memberships never widen a PAT's reach.
                pat_scope = frozenset(pat.workspace_scope)
            else:
                claims = await self.verifier.verify(token)
                user_bearer = token
                pat_scope = None
                self._check_mcp_own_scope(request, claims)
            # TPO-MACH-1: the self-serve flow (a token with NO workspace
            # claim — `derived is not None`) provisions a tenant for the
            # caller: a uuid5(sub) workspace plus an owner membership, and
            # the baseline `taxplan:advisor` scope below. A service/M2M
            # principal must never enter that flow AT ALL — not through the
            # derived workspace, and not through the membership fallback with
            # an X-Workspace-Id header either (a machine `sub` can hold a
            # membership row, and entering under it would still grant the
            # self-serve scopes, which the create-workspace writers then use
            # to provision NEW tenants for the machine). So the whole flow
            # requires a user principal, decided once here from the claims —
            # BEFORE the entitlement door, so a refused machine bearer is not
            # even presented to Ops-Center. A managed workspace (explicit
            # claim) is not self-serve and is unchanged, as is a human token
            # (uc_uid, login-client azp).
            derived = derive_self_serve_workspace(claims)
            if derived is not None and not caller_is_user_principal(claims, self.settings):
                logger.warning(
                    "self-serve refused: non-user principal sub=%s azp=%s",
                    claims.get("sub"),
                    claims.get("azp"),
                )
                raise SelfServeMachineHTTPException(
                    NO_USER_PRINCIPAL_DETAIL,
                    os.environ.get(ONBOARDING_URL_ENV, ONBOARDING_URL_DEFAULT),
                )
            header_ws = request.headers.get(WORKSPACE_HEADER)
            # The door. Asked BEFORE the workspace selection is authorized
            # (no membership lookup) and before any route runs (so a refused
            # caller never gets a workspace row). Off
            # (ENTITLEMENT_CHECK_ENABLED=false) = allowed, today's behaviour.
            org_id: UUID | None = None
            target = _target_workspace(claims, header_ws)
            uc_uid = str(claims.get("uc_uid") or claims.get("sub") or "")
            # TPO-REMOVE-1: with no workspace named by the request, a default
            # the person was removed from is skipped, not fatal, on the reads
            # that list their workspaces (a browser could not learn the others
            # otherwise). Every other route keeps the refusal below: a request
            # must never land in a workspace nobody chose.
            if (
                not header_ws
                and target is not None
                and pat_scope is None
                and _lists_own_workspaces(request)
                and await membership_is_removed(_person_keys(claims), target)
            ):
                target = await self._other_workspace(claims, uc_uid, user_bearer)
                header_ws = str(target)
            if self.settings.ENTITLEMENT_CHECK_ENABLED:
                try:
                    org_id = await self._entitled_org(
                        claims, target, user_bearer, raise_unanswered=True
                    )
                except EntitlementUnansweredError as exc:
                    # An outage is not a refusal: Ops-Center gave no answer
                    # (timeout, connection error, 408/429/5xx, a body that is
                    # not an answer), so the caller gets a retryable 503, never
                    # the 403 "not included in your plan" (TPO-ERRMASK-FIX-1a).
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail=ENTITLEMENT_UNANSWERED_DETAIL,
                    ) from exc
                if org_id is None:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN, detail=NOT_ENTITLED_DETAIL
                    )
            # The caller's own user bearer (None for PAT callers): kept on the
            # request so routes that must ask another service "may THIS caller
            # see X?" (e.g. the Accounting-Ops link check) can present it
            # instead of TPO's own service token (confused-deputy guard).
            request.state.user_bearer = user_bearer or None
            try:
                workspace_id, authorized = resolve_workspace_id(claims, header_ws)
            except HTTPException as exc:
                # Multi-workspace: a header selecting a workspace the token's
                # claims don't cover is allowed ONLY if the user is a member of
                # it (authorized against workspace_membership under RLS). Any
                # other 403 (and all 401s) propagate unchanged.
                #
                # TPO-CLIENT-1: for a PAT principal the fallback authorizes
                # the selection against the PAT's declared workspace_scope
                # (all entries) AND the owner's membership, never against the
                # owner's memberships alone. A PAT without a declared scope
                # has pat_scope = None and is refused (fail closed).
                if exc.status_code == status.HTTP_403_FORBIDDEN and header_ws and uc_uid:
                    selected = UUID(str(header_ws))
                    if pat_scope is not None and selected not in pat_scope:
                        raise
                    if await is_workspace_member(uc_uid, selected):
                        _, claims_authorized = _claim_workspace_ids(claims)
                        workspace_id, authorized = selected, claims_authorized | {selected}
                    else:
                        raise
                else:
                    raise
            # TPO-CLIENT-1: the success path admits on the claims alone; for a
            # PAT principal the resolved workspace must also be a declared one
            # AND the owner must still be a member of it (a row is not a
            # substitute for membership). Humans and service tokens keep the
            # claim-based admission above, unchanged.
            if pat_scope is not None:
                if workspace_id not in pat_scope:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="workspace selector is not authorized for this token",
                    )
                if not await is_workspace_member(uc_uid, workspace_id):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="workspace selector is not authorized for this token",
                    )
            # TPO-REMOVE-1: an app-side removal beats the token's claim. The
            # claim path above admits on the claim and the door alone, and a
            # removal is a SOFT delete, so the tombstone is read here, on the
            # RESOLVED workspace, for REST and the MCP door alike (the door's
            # loopback call re-authenticates here). No row at all keeps the
            # claim admission; see removed_workspace_ids for the rule and
            # subject_keys for who is looked up. The read is never cached: a
            # removal takes effect on the next request (0 s; the door's 60 s
            # allow-cache is not involved). Any error propagates and refuses
            # the request. A PAT is skipped: its fence above already required
            # an active row.
            membership_removed = pat_scope is None and await membership_is_removed(
                _person_keys(claims), workspace_id
            )
            if membership_removed and not _may_be_invitation_accept(request):
                logger.warning(
                    "membership_inactive: removed member refused workspace=%s uc_uid=%s",
                    workspace_id,
                    uc_uid,
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=MEMBERSHIP_INACTIVE_DETAIL,
                )
            if org_id is not None and workspace_id != target:
                # Never let an answer for one workspace's org admit another.
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=NOT_ENTITLED_DETAIL
                )
            scopes = _scopes_from_claims(claims)
            # Self-serve: a UC user with no explicit workspace claim is the
            # advisor of their own derived workspace (RLS-isolated). Managed /
            # firm workspaces still require an explicitly granted taxplan role.
            if derived is not None:
                scopes = scopes | _SELF_SERVE_SCOPES
            request.state.auth_context = AuthContext(
                claims=claims,
                uc_uid=str(claims.get("uc_uid") or claims.get("sub") or ""),
                workspace_id=workspace_id,
                authorized_workspace_ids=authorized,
                scopes=scopes,
                org_id=org_id,
                membership_removed=membership_removed,
            )
        except HTTPException as exc:
            headers = None
            if exc.status_code == 401:
                if is_mcp_path(request.url.path):
                    headers = {
                        "WWW-Authenticate": mcp_www_authenticate(
                            request,
                            token_present=bearer_token_present(request.headers),
                            error=getattr(exc, "challenge_error", None),
                            scope=getattr(exc, "challenge_scope", None),
                        )
                    }
                else:
                    headers = {"WWW-Authenticate": "Bearer"}
            content: dict[str, Any] = {"detail": exc.detail}
            onboarding_url = getattr(exc, "onboarding_url", None)
            if onboarding_url:
                content["onboarding_url"] = str(onboarding_url)
            return JSONResponse(
                status_code=exc.status_code,
                content=content,
                headers=headers,
            )
        return await call_next(request)


def _may_be_invitation_accept(request: Request) -> bool:
    return (
        request.method == "POST"
        and _INVITATION_ACCEPT_PATH.fullmatch(request.scope["path"]) is not None
    )


def _lists_own_workspaces(request: Request) -> bool:
    return request.method == "GET" and request.scope["path"] in _OWN_WORKSPACES_PATHS


def get_user_bearer(request: Request) -> str | None:
    """The caller's own user bearer, or None (PAT callers have none). Routes
    that verify something AGAINST another suite service on the caller's behalf
    must present this, never TPO's service token."""
    value = getattr(request.state, "user_bearer", None)
    return str(value) if value else None


def auth_via_pat(request: Request) -> bool:
    """True when the middleware authenticated this request with a personal
    access token. TPO-FOUR-SMALL-1: the routes a token may call (GET /me,
    GET/POST /workspaces) stay inside the token's own scope and workspaces;
    the flag is what tells them the caller is a token, not a session."""
    return bool(getattr(request.state, "auth_via_pat", False))


def service_azp_client_ids(settings: Settings) -> set[str]:
    """azp values this deployment knows are service (M2M) clients, not the
    end-user login client: the Accounting-Ops audience and the Brigade
    exchange client. KEYCLOAK_CLIENT_ID is deliberately NOT here: the
    frontend signs users in through that same client, so a real advisor's
    token carries azp = KEYCLOAK_CLIENT_ID and testing azp against it would
    refuse every real user (TPO23-R3-1)."""
    configured = (
        settings.ACCOUNTING_OPS_AUDIENCE,
        settings.BRIGADE_CLIENT_ID,
    )
    return {item.strip() for item in configured if isinstance(item, str) and item.strip()}


def is_oa1_service_account_token(claims: dict[str, Any]) -> bool:
    """Seat CLFT-1217A-410 item 3 (one rule in all seven OA-1 halves): a
    service-account token is EXACTLY a non-empty string ``client_id`` claim
    whose ``preferred_username`` equals ``service-account-`` + that client id
    lower-cased (Keycloak lower-cases usernames). Nothing else qualifies: a
    username-only match never does, and there is no ``clientId`` or ``azp``
    fallback. The exemption is never narrowed by an app setting or client
    list."""
    client_id = claims.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        return False
    preferred = claims.get("preferred_username")
    return isinstance(preferred, str) and preferred == (
        SERVICE_ACCOUNT_USERNAME_PREFIX + client_id.lower()
    )


def caller_is_user_principal(claims: dict[str, Any], settings: Settings) -> bool:
    """True only for a real end-user principal, never a service/M2M token.

    ``JWTAuthMiddleware`` stamps ``user_bearer`` on ANY verified JWT (auth.py),
    so a client-credentials service token reaches a route looking like a user
    bearer. AO's link-verification route answers membership honestly only for a
    user token (a service token is floored to viewer on every workspace), so a
    service principal must never be used to verify an Accounting-Ops link.

    A client-credentials token is told apart by: no ``uc_uid`` claim, OR a
    ``preferred_username`` starting ``service-account-``, OR a ``client_id`` /
    ``clientId`` claim (Keycloak stamps those on service-account tokens). The
    ``azp`` is only ever tested against the service denylist, never against
    the app's own login client, because users log in through that client too."""
    if not claims.get("uc_uid"):
        return False
    preferred = claims.get("preferred_username")
    if isinstance(preferred, str) and preferred.startswith(SERVICE_ACCOUNT_USERNAME_PREFIX):
        return False
    if claimed_client_ids(claims):
        return False
    return claims.get("azp") not in service_azp_client_ids(settings)


def require_scopes(
    required: Iterable[str], *, allow_removed: bool = False
) -> Callable[[Request], AuthContext]:
    """``allow_removed`` is for the invitation-accept route only: it lets a
    context marked membership_removed through, and the route must then refuse
    everything but the invitation (TPO-REMOVE-1)."""
    required_set = set(required)

    def dependency(request: Request) -> AuthContext:
        ctx = getattr(request.state, "auth_context", None)
        if not isinstance(ctx, AuthContext):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="not authenticated",
            )
        if ctx.membership_removed and not allow_removed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=MEMBERSHIP_INACTIVE_DETAIL
            )
        if "taxplan:admin" in ctx.scopes:
            return ctx
        if not required_set.issubset(ctx.scopes):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="insufficient scope")
        return ctx

    return dependency
