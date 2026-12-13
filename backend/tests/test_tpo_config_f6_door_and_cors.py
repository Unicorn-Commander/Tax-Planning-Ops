"""TPO-CONFIG-F6: the door stamp is server-side; a hostless CORS origin
refuses to boot.

Two audit-provenance hygiene fixes (no fence is involved):

* the client's X-UC-Door header is audit text only. A browser is
  classified by the server (our frontend origin => gui, any other origin
  => api) and the MCP path is the MCP door, whatever the caller claims;
  only a request with no browser signal (a server-side caller, the MCP
  doors' loopback) may carry the header as its audit label. A client can
  no longer relabel its own traffic in the audit trail.

* CORS_ORIGINS must not contain an origin without a host: a deploy that
  leaves DOMAIN empty interpolates it to ["https://"], which would match
  every https request (CORS allow-list and the door's gui detection
  alike). Settings refuses to construct, i.e. the app refuses to boot.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from app.core import auth as authmod
from app.core.config import Settings


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "ENTITLEMENT_CHECK_ENABLED": False,
        "STANDALONE_MODE": False,
        "CORS_ORIGINS": ["https://taxplanningops.example.com"],
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


class _StubVerifier:
    async def verify(self, token: str) -> dict[str, Any]:
        del token
        # A production human token: uc_uid present, an app scope, no
        # workspace claim (self-serve).
        return {
            "sub": "fictional-advisor-42",
            "uc_uid": "fictional-advisor-42",
            "scope": "taxplan:advisor",
        }


def _request(path: str, method: str, headers: dict[str, str] | None = None) -> Request:
    raw: list[tuple[bytes, bytes]] = [
        (b"authorization", b"Bearer fictional.keycloak.jwt"),
    ]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode(), value.encode()))
    return Request(
        {
            "type": "http",
            "method": method,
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


@pytest.fixture(autouse=True)
def _no_removals(monkeypatch: pytest.MonkeyPatch) -> None:
    # No database in these tests: the caller has no removal on record.
    async def _removed(*_args: object) -> bool:
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", _removed)


def _dispatch(
    path: str, method: str, headers: dict[str, str] | None
) -> dict[str, Any]:
    """Run one request through the real middleware; capture the door stamp
    the way the audit layer reads it (current_door)."""
    from app.core.request_context import current_door

    mw = authmod.JWTAuthMiddleware(
        app=lambda *a, **k: None,
        settings=_settings(),
        verifier=_StubVerifier(),
    )
    reached: dict[str, Any] = {}

    async def call_next(req: Request) -> Response:
        reached["door"] = current_door.get()
        return Response(status_code=200)

    response = asyncio.run(mw.dispatch(_request(path, method, headers), call_next))
    assert response.status_code == 200
    return reached


def test_gui_origin_is_not_relabelled_by_the_client_header() -> None:
    """A browser from our frontend origin is the GUI, even when it claims
    the MCP door in its own header (TPO-CONFIG-F6: header is audit text
    only, never trusted to classify a browser request)."""
    reached = _dispatch(
        "/api/v1/me",
        "GET",
        {"Origin": "https://taxplanningops.example.com", "X-UC-Door": "mcp"},
    )
    assert reached["door"] == "gui"


def test_foreign_origin_is_api_even_when_the_client_claims_gui() -> None:
    """A browser that is NOT ours gets no gui stamp, whatever its header
    says: a client can no longer forge the provenance of its own traffic."""
    reached = _dispatch(
        "/api/v1/me",
        "GET",
        {"Origin": "https://attacker.example.com", "X-UC-Door": "gui"},
    )
    assert reached["door"] == "api"


def test_mcp_path_is_the_mcp_door_without_any_header() -> None:
    """The MCP path classifies itself: a server-side caller on it needs no
    header to be stamped mcp."""
    reached = _dispatch("/api/v1/mcp", "POST", None)
    assert reached["door"] == "mcp"


@pytest.mark.parametrize(
    "origins",
    [
        ["https://"],
        ["http://"],
        [""],
        ["https://", "https://taxplanningops.example.com"],
    ],
)
def test_hostless_cors_origin_refuses_boot(origins: list[str]) -> None:
    """Empty DOMAIN interpolates the deploy origin to a bare scheme; that
    must refuse to boot, not serve a wildcard (TPO-CONFIG-F6)."""
    with pytest.raises(ValidationError, match="has no host"):
        Settings(_env_file=None, CORS_ORIGINS=origins)


def test_hostless_cors_origin_from_env_refuses_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deploy path: compose passes the JSON list as an env string, and
    the empty-DOMAIN ring interpolates it to a bare scheme."""
    monkeypatch.setenv("CORS_ORIGINS", '["https://"]')
    with pytest.raises(ValidationError, match="has no host"):
        Settings(_env_file=None)


def test_valid_cors_origins_still_boot() -> None:
    settings = Settings(
        _env_file=None,
        CORS_ORIGINS=["https://taxplanningops.example.com"],
    )
    assert settings.CORS_ORIGINS == ["https://taxplanningops.example.com"]
    default = Settings(_env_file=None)
    assert default.CORS_ORIGINS == ["http://localhost:3000"]
