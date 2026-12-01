from __future__ import annotations

import hashlib
import logging
import time
from uuid import UUID

import httpx

from app.core.config import Settings

logger = logging.getLogger("tax_planning_ops.entitlement")

# --- Ops-Center tax_ops_access (the door) -----------------------------------
# Ops-Center owns plan entitlements. It answers
#   GET {OPS_CENTER_URL}/api/v1/entitlements?feature_key=tax_ops_access
# for the caller's OWN Keycloak bearer with
#   {"org_id", "org_name", "display_name", "slug", "tier", "role",
#    "entitlements": [...], "authorized": bool}
# Allowed ONLY on 200 with authorized is True AND an org bound to the
# workspace being entered: when the caller asks for ``org_id`` (the workspace's
# trusted org, resolved server-side) the answer's org_id must equal it exactly;
# with no org to ask for (a self-serve caller whose own workspace is not bound
# yet) the answer must name a canonical org uuid, which the caller is then
# bound to. Anything else (401/403/404/5xx, timeout, connection error,
# malformed JSON, missing or non-bool "authorized", a missing or different
# org_id) is a refusal: fail closed. Only a positive answer is cached, per
# (sub, requested org, bearer digest), for at most _TAX_OPS_CACHE_TTL_SECONDS:
# an answer for org A never serves org B, and a new bearer (a new session) is
# asked again. A refusal is never cached. The bearer itself is never stored.
TAX_OPS_FEATURE_KEY = "tax_ops_access"
_TAX_OPS_TIMEOUT_SECONDS = 3.0
_TAX_OPS_CACHE_TTL_SECONDS = 60.0
# (sub, requested org or "", sha256(bearer)) -> (allowed at, the org answered for)
_tax_ops_allowed: dict[tuple[str, str, str], tuple[float, str]] = {}


def clear_entitlement_cache() -> None:
    _tax_ops_allowed.clear()


def _refuse(reason: str) -> None:
    # One line per refused request, the status/reason only: never the token,
    # never the response body.
    logger.warning("tax_ops_access refused: %s", reason)


class EntitlementUnansweredError(Exception):
    """Ops-Center gave no answer (timeout, connection error, 408/429/5xx, a body
    that is not an answer): neither a yes nor a no. Raised only on request."""


def _unanswered(reason: str, raise_unanswered: bool) -> None:
    _refuse(reason)
    if raise_unanswered:
        raise EntitlementUnansweredError(reason)


def _canonical_org(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        canonical = str(UUID(value))
    except ValueError:
        return None
    return canonical if canonical == value else None


async def tax_ops_org(
    *,
    bearer: str,
    sub: str,
    settings: Settings,
    org_id: str | None = None,
    raise_unanswered: bool = False,
) -> str | None:
    """The Ops-Center org that entitles this caller to Tax-Planning-Ops, or None.

    ``bearer`` is the caller's own Keycloak access token. ``org_id`` is the
    TRUSTED org of the workspace being entered (never taken from the request);
    it is forwarded as ``?org_id=`` and the answer must be for exactly that org.
    Without it, the org Ops-Center resolves for the caller is returned. No answer
    is a refusal (None), unless ``raise_unanswered`` asks to tell the two apart
    (EntitlementUnansweredError). Callers must check
    ``ENTITLEMENT_CHECK_ENABLED`` themselves: this always asks."""
    base = settings.OPS_CENTER_URL.strip().rstrip("/")
    if not base:
        _refuse("OPS_CENTER_URL is not set")
        return None
    if not bearer or not sub:
        _refuse("no user bearer to present")
        return None
    key = (sub, org_id or "", hashlib.sha256(bearer.encode()).hexdigest())
    now = time.monotonic()
    cached = _tax_ops_allowed.get(key)
    if cached is not None and now - cached[0] < _TAX_OPS_CACHE_TTL_SECONDS:
        return cached[1]
    _tax_ops_allowed.pop(key, None)
    params = {"feature_key": TAX_OPS_FEATURE_KEY}
    if org_id:
        params["org_id"] = org_id
    try:
        async with httpx.AsyncClient(timeout=_TAX_OPS_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{base}/api/v1/entitlements",
                params=params,
                headers={"Authorization": f"Bearer {bearer}"},
            )
    except httpx.TimeoutException:
        _unanswered("timeout", raise_unanswered)
        return None
    except httpx.HTTPError as exc:
        _unanswered(f"connection error ({type(exc).__name__})", raise_unanswered)
        return None
    if response.status_code in (408, 429) or response.status_code >= 500:
        _unanswered(f"status {response.status_code}", raise_unanswered)
        return None
    if response.status_code != 200:
        _refuse(f"status {response.status_code}")
        return None
    try:
        body = response.json()
    except ValueError:
        _unanswered("status 200, malformed JSON", raise_unanswered)
        return None
    if not isinstance(body, dict) or not isinstance(body.get("authorized"), bool):
        _unanswered("status 200, no boolean 'authorized'", raise_unanswered)
        return None
    if body["authorized"] is not True:
        _refuse("status 200, authorized false")
        return None
    answered = _canonical_org(body.get("org_id"))
    if answered is None:
        _unanswered("status 200, no org_id", raise_unanswered)
        return None
    if org_id and answered != org_id:
        _refuse("status 200, org_id is not the workspace's org")
        return None
    _tax_ops_allowed[key] = (now, answered)
    return answered


def log_entitlement_config(settings: Settings) -> None:
    """One startup error line when the check is on but has nowhere to ask."""
    if settings.ENTITLEMENT_CHECK_ENABLED and not settings.OPS_CENTER_URL.strip():
        logger.error(
            "ENTITLEMENT_CHECK_ENABLED=true but OPS_CENTER_URL is empty: "
            "every caller will be refused"
        )


def tpo_controls(settings: Settings) -> dict[str, bool]:
    """The TPO-CONFIG-F5 boot line: ONE INFO record per startup named
    "tpo_controls" carrying ONLY booleans, so a misconfigured ring is
    visible at boot without a secret or a URL ever touching the log.

    Keys: storage_configured (both Garage keys set),
    pdf_service_configured (PDF_SERVICE_URL set),
    entitlement_check_enabled, standalone_mode, docs_enabled (ENV is not
    prod), llm_configured (LLM_GATEWAY_URL set), allow_no_storage
    (TPO_ALLOW_NO_STORAGE), production (ENV is prod). The values are
    booleans only; this helper never returns a URL or a secret value.
    """
    return {
        "storage_configured": bool(
            settings.GARAGE_ACCESS_KEY and settings.GARAGE_SECRET_KEY
        ),
        "pdf_service_configured": bool(settings.PDF_SERVICE_URL),
        "entitlement_check_enabled": bool(settings.ENTITLEMENT_CHECK_ENABLED),
        "standalone_mode": bool(settings.STANDALONE_MODE),
        "docs_enabled": settings.ENV != "prod",
        "llm_configured": bool(settings.LLM_GATEWAY_URL),
        "allow_no_storage": bool(settings.TPO_ALLOW_NO_STORAGE),
        "production": settings.ENV == "prod",
    }


def log_tpo_controls(settings: Settings) -> None:
    """Emit the one INFO boot line. Never a secret or URL value: the dict
    above is booleans only, and JSON keeps it on a single greppable line."""
    import json

    logger.info("tpo_controls %s", json.dumps(tpo_controls(settings), sort_keys=True))
