"""TPO-FOUR-SMALL-1 (item 3): the sign-in server's keys.

An unknown key id (kid) means the JWKS cache may simply predate a key
rotation, so a fresh read is the right answer -- but only one, and only
sometimes:

- an unknown kid may force a fresh read at most once in ten seconds;
- one forced read serves every caller waiting on it (concurrent unknown-kid
  requests must not each re-read);
- a failed fresh read must not throw away the good set: known kids keep
  verifying against the last good set, and the unknown kid gets a 401
  "unknown jwt key" (the honest answer) instead of a transport error 500.

The tests drive KeycloakVerifier directly with a scripted JWKS endpoint
(counting every GET, optionally failing, optionally slow) and a fake
monotonic clock. All subjects and hosts are fictional.

Red on main: _resolve_key forced a fresh read on EVERY unknown kid (no
window, no single-flight: N concurrent unknown-kid requests made N reads) and
a failed forced read propagated the transport error instead of answering 401
against the still-good set.
"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jose import jwt

from app.core.config import Settings
from app.integrations import keycloak as kc
from app.integrations.keycloak import KeycloakVerifier

ISSUER = "https://auth.example.com/realms/uchub"
SUBJECT = "fictional-jwks-subject"

KID_K1 = "fictional-kid-1"
KID_K2 = "fictional-kid-2"

_PRIVATE_1 = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_2 = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(private: rsa.RSAPrivateKey) -> str:
    return private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _b64_int(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    raw = value.to_bytes(length, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwk(private: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    numbers = private.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64_int(numbers.n),
        "e": _b64_int(numbers.e),
    }


JWK_1 = _jwk(_PRIVATE_1, KID_K1)
JWK_2 = _jwk(_PRIVATE_2, KID_K2)

_PEMS = {KID_K1: _pem(_PRIVATE_1), KID_K2: _pem(_PRIVATE_2)}


def _token(kid: str, *, sign_with: str = KID_K1) -> str:
    """A token whose header names ``kid`` (the JWKS lookup key). Unknown kids
    are signed with the known key: the signature check only happens once the
    JWKS has a key for the kid, so an unknown kid 401s at the key lookup."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "uc_uid": SUBJECT,
        "aud": "tax-planning-ops",
        "azp": "tax-planning-ops",
        "iat": now,
        "exp": now + 600,
        "scope": "openid profile taxplan:advisor",
    }
    encoded = jwt.encode(claims, _PEMS[sign_with], algorithm="RS256", headers={"kid": kid})
    assert isinstance(encoded, str)
    return encoded


def _settings() -> Settings:
    return Settings(
        ENV="dev",
        STANDALONE_MODE=False,
        KEYCLOAK_ISSUER=ISSUER,
        KEYCLOAK_CLIENT_ID="tax-planning-ops",
        KEYCLOAK_AUDIENCE="tax-planning-ops",
        _env_file=None,
    )


class _JWKSResponse:
    def __init__(self, keys: list[dict[str, Any]]) -> None:
        self._keys = keys

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"keys": self._keys}


class _JWKSServer:
    """A scripted JWKS endpoint: serves ``serve[i]`` on the i-th GET (the last
    body repeats), records every GET, may fail from ``fail_after`` onward and
    may delay each answer so concurrent callers overlap."""

    def __init__(
        self,
        serve: list[list[dict[str, Any]]],
        *,
        fail_after: int | None = None,
        delay: float = 0.0,
    ) -> None:
        self.serve = serve
        self.fail_after = fail_after
        self.delay = delay
        self.gets: list[int] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = self

        class _Client:
            def __init__(self, *args: object, **kwargs: object) -> None:
                del args, kwargs

            async def __aenter__(self) -> _Client:
                return self

            async def __aexit__(self, *exc: object) -> bool:
                del exc
                return False

            async def get(self, url: str) -> _JWKSResponse:
                del url
                index = len(server.gets)
                server.gets.append(index)
                if server.delay:
                    await asyncio.sleep(server.delay)
                if server.fail_after is not None and index >= server.fail_after:
                    raise httpx.ConnectError("fictional outage")
                keys = server.serve[min(index, len(server.serve) - 1)]
                return _JWKSResponse(list(keys))

        monkeypatch.setattr(kc.httpx, "AsyncClient", _Client)


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    # raising=False: on a base without the fix the module has no _now hook and
    # the stub simply goes unused (the guard tests must run there too).
    clock = _Clock()
    monkeypatch.setattr(kc, "_now", clock, raising=False)
    return clock


async def _refuse_unknown(verifier: KeycloakVerifier, kid: str) -> HTTPException:
    with pytest.raises(HTTPException) as excinfo:
        await verifier.verify(_token(kid))
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == "unknown jwt key"
    return excinfo.value


async def test_unknown_kid_forces_at_most_one_fresh_read_per_ten_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window: one forced read per ten seconds. Inside the window a
    further unknown kid gets no read (it is 401 against the last read); after
    the window elapses the next unknown kid may force one."""
    server = _JWKSServer(serve=[[JWK_1]])
    server.install(monkeypatch)
    clock = _install_clock(monkeypatch)
    verifier = KeycloakVerifier(_settings())

    await verifier.verify(_token(KID_K1))
    assert len(server.gets) == 1  # the initial load

    await _refuse_unknown(verifier, "unknown-x")
    assert len(server.gets) == 2  # the one allowed forced read

    await _refuse_unknown(verifier, "unknown-y")
    assert len(server.gets) == 2, "inside the window there must be no fresh read"

    clock.advance(10.0)
    await _refuse_unknown(verifier, "unknown-z")
    assert len(server.gets) == 3, "after the window the next unknown kid may read"


async def test_concurrent_unknown_kid_callers_share_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ten unknown-kid requests landing at once make exactly ONE forced read,
    and every caller gets the honest 401 (the key is still missing after the
    shared read). Red on main: each caller forced its own read (ten)."""
    server = _JWKSServer(serve=[[JWK_1]], delay=0.05)
    server.install(monkeypatch)
    _install_clock(monkeypatch)
    verifier = KeycloakVerifier(_settings())

    await verifier.verify(_token(KID_K1))  # initial load
    results = await asyncio.gather(
        *(verifier.verify(_token("unknown-x")) for _ in range(10)),
        return_exceptions=True,
    )
    assert [type(r) for r in results] == [HTTPException] * 10
    assert len(server.gets) == 2, "one read serves every waiting caller"


async def test_cancelled_first_caller_does_not_kill_the_shared_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three unknown-kid callers wait on the one shared forced read and the
    first caller is cancelled mid-read: the read must not die with its first
    caller. The other two waiters get the new key that the one read fetched
    (a rotation), and exactly one forced read ran. Red before the fix: the
    in-flight read was a plain await, so the first caller's cancellation
    cancelled the shared read (no one got the new key), and waiters arriving
    inside the window answered 401 without ever waiting on the read."""
    server = _JWKSServer(serve=[[JWK_1], [JWK_1, JWK_2]], delay=0.05)
    server.install(monkeypatch)
    _install_clock(monkeypatch)
    verifier = KeycloakVerifier(_settings())

    await verifier.verify(_token(KID_K1))  # initial load
    assert len(server.gets) == 1

    token = _token(KID_K2, sign_with=KID_K2)
    first = asyncio.create_task(verifier.verify(token))
    second = asyncio.create_task(verifier.verify(token))
    third = asyncio.create_task(verifier.verify(token))
    while verifier._unknown_kid_refetch is None or verifier._unknown_kid_refetch.done():
        await asyncio.sleep(0.001)
    first.cancel()
    results = await asyncio.gather(first, second, third, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert results[1]["sub"] == SUBJECT
    assert results[2]["sub"] == SUBJECT
    assert len(server.gets) == 2, "one read serves all waiting callers"


async def test_failed_fresh_read_keeps_the_good_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed forced read: the unknown kid gets 401 unknown-key (not a
    transport-error 500), the known kid still verifies against the last good
    set, and the failed read still consumes the ten-second budget (no retry
    storm while the signer is down). Red on main: the transport error
    propagated out of verify()."""
    server = _JWKSServer(serve=[[JWK_1]], fail_after=1)
    server.install(monkeypatch)
    _install_clock(monkeypatch)
    verifier = KeycloakVerifier(_settings())

    claims = await verifier.verify(_token(KID_K1))
    assert claims["sub"] == SUBJECT
    assert len(server.gets) == 1

    await _refuse_unknown(verifier, "unknown-x")
    assert len(server.gets) == 2, "the forced read ran and failed"

    await verifier.verify(_token(KID_K1))  # the good set is still serving
    await _refuse_unknown(verifier, "unknown-y")  # inside the window: no retry
    assert len(server.gets) == 2


async def test_known_kid_serves_from_cache_without_fresh_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard: a kid that IS in the cached set never triggers a forced read
    (only the TTL refresh keeps that set fresh)."""
    server = _JWKSServer(serve=[[JWK_1]])
    server.install(monkeypatch)
    _install_clock(monkeypatch)
    verifier = KeycloakVerifier(_settings())

    await verifier.verify(_token(KID_K1))
    await verifier.verify(_token(KID_K1))
    assert len(server.gets) == 1


async def test_unknown_kid_verified_after_the_shared_read_found_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rotation in the ordinary case: the signer added K2 after the cache
    loaded; the unknown-kid forced read fetches the new set and K2 verifies
    (the pre-existing behaviour the window must keep working)."""
    server = _JWKSServer(serve=[[JWK_1], [JWK_1, JWK_2]])
    server.install(monkeypatch)
    _install_clock(monkeypatch)
    verifier = KeycloakVerifier(_settings())

    await verifier.verify(_token(KID_K1))
    claims = await verifier.verify(_token(KID_K2, sign_with=KID_K2))
    assert claims["sub"] == SUBJECT
    assert len(server.gets) == 2
