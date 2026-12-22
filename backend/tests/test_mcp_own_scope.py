"""TPO-OA1-OWN-SCOPE-1: sign-in tokens must carry Tax-Planning-Ops' own MCP
scope at the MCP door, behind TPO_MCP_OWN_SCOPE_MODE (off|log|enforce, off by
default). Fixtures are fictional; tokens are signed with an in-process test key.
Same style as test_mcp_oauth.py.
"""
from __future__ import annotations

import base64
import logging
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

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
OWN_SCOPE = "mcp-tax-planning-ops"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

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


def _claims(**overrides: object) -> dict[str, object]:
    now = int(time.time())
    body: dict[str, object] = {
        "iss": ISSUER,
        "sub": "fictional-advisor-001",
        "uc_uid": "fictional-advisor-001",
        "aud": "tax-planning-ops",
        "azp": "tax-planning-ops",
        "iat": now,
        "exp": now + 600,
        # A sign-in token minted BEFORE the realm-side scope exists: no
        # mcp-tax-planning-ops in `scope`.
        "scope": "openid profile taxplan:advisor",
    }
    body.update(overrides)
    return body


def _sign(claims: dict[str, object]) -> str:
    encoded = jwt.encode(claims, _PRIVATE_PEM, algorithm="RS256", headers={"kid": KID})
    assert isinstance(encoded, str)
    return encoded


def _app(monkeypatch: pytest.MonkeyPatch, **env: str) -> TestClient:
    monkeypatch.setattr("app.integrations.keycloak.httpx.AsyncClient", _JWKSClient)

    async def not_removed(*args: object) -> bool:
        return False

    async def is_member(*args: object) -> bool:
        return True

    async def no_touch(*args: object) -> None:
        return None

    monkeypatch.setattr(authmod, "membership_is_removed", not_removed)
    monkeypatch.setattr(authmod, "is_workspace_member", is_member)
    monkeypatch.setattr(authmod, "_touch_pat_last_used", no_touch)
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "false")
    monkeypatch.setenv("PUBLIC_BASE_URL", PUBLIC)
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("KEYCLOAK_CLIENT_ID", "tax-planning-ops")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "tax-planning-ops")
    monkeypatch.setenv("KEYCLOAK_EXPECTED_AUDIENCES", "")
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return TestClient(create_app())


def _post_mcp(client: TestClient, claims: dict[str, object]) -> Any:
    return client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {_sign(claims)}"},
        json=INIT,
    )


# (0) the exported OA-1 predicate itself (seat CLFT-1217A-410 item 3).


def test_is_oa1_service_account_token_exact_rule() -> None:
    is_sa = authmod.is_oa1_service_account_token
    assert is_sa(
        {"client_id": "Nightly-Batch", "preferred_username": "service-account-nightly-batch"}
    )
    # Username-only match never qualifies.
    assert not is_sa({"preferred_username": "service-account-nightly-batch"})
    # No `clientId` fallback: the pre-v22 spelling is not the rule.
    assert not is_sa({"clientId": "nightly-batch", "preferred_username": "x"})
    # No azp fallback.
    assert not is_sa({"azp": "nightly-batch", "preferred_username": "service-account-nightly-batch"})
    # Non-string or empty client_id never qualifies.
    assert not is_sa({"client_id": 7, "preferred_username": "service-account-7"})
    assert not is_sa({"client_id": "", "preferred_username": "service-account-"})
    # A non-matching username is a person.
    assert not is_sa({"client_id": "nightly-batch", "preferred_username": "alice"})
    # Username is compared as-is against the LOWER-CASED client id.
    assert not is_sa({"client_id": "nightly-batch", "preferred_username": "Service-Account-Nightly-Batch"})


# (a) metadata per mode.


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (
            "off",
            ["openid", "profile", "email", "offline_access", "mcp"],
        ),
        (
            "log",
            [
                "openid",
                "profile",
                "email",
                "offline_access",
                OWN_SCOPE,
                "mcp",
            ],
        ),
        (
            "enforce",
            ["openid", "profile", "email", "offline_access", OWN_SCOPE],
        ),
    ],
)
def test_metadata_scopes_per_mode(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected: list[str]
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE=mode)
    body = client.get("/.well-known/oauth-protected-resource/api/v1/mcp").json()
    assert body["scopes_supported"] == expected


TODAY_SCOPES = ["openid", "profile", "email", "offline_access", "mcp"]


@pytest.mark.parametrize("raw", [None, "", "   ", "nonsense"])
def test_default_mode_is_off(monkeypatch: pytest.MonkeyPatch, raw: str | None) -> None:
    # Unset, blank, spaces-only and an unknown word all resolve to off.
    if raw is None:
        monkeypatch.delenv("TPO_MCP_OWN_SCOPE_MODE", raising=False)
    else:
        monkeypatch.setenv("TPO_MCP_OWN_SCOPE_MODE", raw)
    get_settings.cache_clear()
    client = _app(monkeypatch)
    body = client.get("/.well-known/oauth-protected-resource").json()
    assert body["scopes_supported"] == TODAY_SCOPES


@pytest.mark.parametrize("raw", ["nonsense", "LoGx", "enforce2"])
def test_unknown_mode_reads_as_off_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    raw: str,
) -> None:
    from app import oauth_discovery

    monkeypatch.setattr(oauth_discovery, "_unknown_scope_mode_logged", False)
    monkeypatch.setenv("TPO_MCP_OWN_SCOPE_MODE", raw)
    get_settings.cache_clear()
    with caplog.at_level(logging.WARNING, logger="tax_planning_ops.oauth_discovery"):
        assert oauth_discovery.mcp_own_scope_mode() == "off"
        assert oauth_discovery.mcp_own_scope_mode() == "off"
    warnings = [r for r in caplog.records if "TPO_MCP_OWN_SCOPE_MODE" in r.getMessage()]
    assert len(warnings) == 1
    assert "using off" in warnings[0].getMessage()


def test_log_and_enforce_only_on_exact_word(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import oauth_discovery

    monkeypatch.setenv("TPO_MCP_OWN_SCOPE_MODE", "LOG")
    get_settings.cache_clear()
    assert oauth_discovery.mcp_own_scope_mode() == "log"
    monkeypatch.setenv("TPO_MCP_OWN_SCOPE_MODE", "  Enforce  ")
    get_settings.cache_clear()
    assert oauth_discovery.mcp_own_scope_mode() == "enforce"


def test_off_mode_door_writes_no_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="off")
    with caplog.at_level(logging.INFO, logger="tax_planning_ops.entitlement"):
        assert _post_mcp(client, _claims()).status_code == 200
    assert [r for r in caplog.records if "mcp-own-scope" in r.getMessage()] == []


# (b) a realm sign-in token WITH the own scope: accepted at the MCP door in
# every mode.


@pytest.mark.parametrize("mode", ["off", "log", "enforce"])
def test_mcp_accepts_token_with_own_scope_in_all_modes(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE=mode)
    response = _post_mcp(client, _claims(scope=f"openid profile {OWN_SCOPE}"))
    assert response.status_code == 200
    assert response.json()["result"]["protocolVersion"] == "2025-06-18"


# (c) a realm sign-in token WITHOUT the own scope.


@pytest.mark.parametrize("mode", ["off", "log"])
def test_mcp_accepts_token_without_own_scope_when_not_enforcing(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE=mode)
    response = _post_mcp(client, _claims())
    assert response.status_code == 200


def test_mcp_log_mode_person_line_carries_class_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="log")
    token = _sign(_claims(azp="unicorn-login"))
    with caplog.at_level(logging.INFO, logger="tax_planning_ops.entitlement"):
        response = client.post(
            "/api/v1/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json=INIT,
        )
    assert response.status_code == 200
    hits = [r for r in caplog.records if "mcp-own-scope" in r.getMessage()]
    assert len(hits) == 1
    assert hits[0].levelno == logging.INFO
    message = hits[0].getMessage()
    assert "class=person" in message
    # Fails if a loosened log line leaks an id again (the old azp= form).
    assert "unicorn-login" not in message
    assert "fictional-advisor-001" not in message
    assert token not in message
    assert OWN_SCOPE in message


def test_mcp_enforce_refuses_token_without_own_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    token = _sign(_claims())
    response = client.post(
        "/api/v1/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json=INIT,
    )
    assert response.status_code == 401
    www = response.headers["www-authenticate"]
    assert 'realm="tax-planning-ops-mcp"' in www
    assert 'error="insufficient_scope"' in www
    assert f'scope="{OWN_SCOPE}"' in www
    assert f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/api/v1/mcp"' in www
    assert token not in response.text
    assert token not in www


def test_mcp_enforce_off_mode_accepts_without_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="off")
    assert _post_mcp(client, _claims()).status_code == 200


# (d) PAT and service principals at the MCP door are unaffected in enforce.


def test_mcp_enforce_does_not_touch_personal_api_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pat = SimpleNamespace(
        id=uuid4(),
        owner_uc_uid="fictional-advisor-001",
        scopes=["taxplan:advisor"],
        workspace_scope=[uuid4()],
    )

    async def _find_pat(*args: object, **kwargs: object) -> Any:
        del args, kwargs
        return pat

    monkeypatch.setattr(authmod, "find_active_pat_by_token", _find_pat)
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    response = client.post(
        "/api/v1/mcp",
        headers={"Authorization": "Bearer " + "tpo_pat_" + "a" * 43},
        json=INIT,
    )
    assert response.status_code == 200
    assert response.json()["result"]["protocolVersion"] == "2025-06-18"


def _service_claims(**overrides: object) -> dict[str, object]:
    # Seat CLFT-1217A-410 item 3 shape: client_id AND the matching
    # service-account-<client_id> username.
    claims = _claims(
        client_id="accounting-ops-service",
        preferred_username="service-account-accounting-ops-service",
        workspace_id=str(uuid4()),
        scope="openid profile",
    )
    claims.update(overrides)
    claims.pop("uc_uid")
    return claims


def test_mcp_enforce_does_not_touch_service_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    response = _post_mcp(client, _service_claims())
    assert response.status_code == 200


def test_enforce_service_account_uppercase_client_id_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    response = _post_mcp(
        client,
        _service_claims(
            client_id="Accounting-Ops-Service",
            preferred_username="service-account-accounting-ops-service",
        ),
    )
    assert response.status_code == 200


def test_enforce_client_id_with_nonmatching_username_is_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    response = _post_mcp(
        client,
        _service_claims(preferred_username="service-account-other-client"),
    )
    assert response.status_code == 401
    assert 'error="insufficient_scope"' in response.headers["www-authenticate"]


def test_enforce_username_only_service_account_is_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    claims = _service_claims()
    claims.pop("client_id")
    response = _post_mcp(client, claims)
    assert response.status_code == 401
    assert 'error="insufficient_scope"' in response.headers["www-authenticate"]


def test_enforce_refusal_line_says_class_person(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    token = _sign(_claims(azp="unicorn-login"))
    with caplog.at_level(logging.INFO, logger="tax_planning_ops.entitlement"):
        response = client.post(
            "/api/v1/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json=INIT,
        )
    assert response.status_code == 401
    hits = [r for r in caplog.records if "mcp-own-scope" in r.getMessage()]
    assert len(hits) == 1
    message = hits[0].getMessage()
    assert "class=person" in message and "refused" in message
    assert "unicorn-login" not in message and token not in message


def test_mcp_log_mode_service_token_writes_service_class_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="log")
    token = _sign(_service_claims())
    with caplog.at_level(logging.INFO, logger="tax_planning_ops.entitlement"):
        response = client.post(
            "/api/v1/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json=INIT,
        )
    assert response.status_code == 200
    hits = [r for r in caplog.records if "mcp-own-scope" in r.getMessage()]
    assert len(hits) == 1
    message = hits[0].getMessage()
    assert "class=service" in message and "exempt" in message
    assert "accounting-ops-service" not in message and token not in message


# (e) a non-MCP route with a realm token lacking the scope is unaffected.


def test_enforce_does_not_touch_non_mcp_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _app(monkeypatch, TPO_MCP_OWN_SCOPE_MODE="enforce")
    response = client.get(
        "/api/v1/healthz",
        headers={"Authorization": f"Bearer {_sign(_claims())}"},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
