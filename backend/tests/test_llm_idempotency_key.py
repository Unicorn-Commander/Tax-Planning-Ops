"""TPO-F92-LLM-IDEM: every retry of one logical LLM call carries the SAME key.

The chat() retry loop re-sends the same request on 502/503/504 and on
transport errors. Without an idempotency key a gateway that dedupes (or
bills) per attempt sees N logical calls for one. The client now derives one
stable ``Idempotency-Key`` from the exact request (model + payload) BEFORE the
loop, so every attempt — first and retry — carries the same key, and two
different requests carry different keys.

The transport is an httpx.MockTransport (no network); the retry backoff sleep
is stubbed out so the tests run instantly. All hosts and subjects are
fictional.
"""
from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.integrations import llm


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        LLM_GATEWAY_URL="https://llm-gateway.example.com",
        LLM_TEXT_MODEL="fictional-model",
    )


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(recording)
        return real(*args, **kwargs)

    monkeypatch.setattr(llm.httpx, "AsyncClient", factory)
    monkeypatch.setattr(llm.asyncio, "sleep", lambda _s: _noop())
    return seen


async def _noop() -> None:
    return None


def _ok() -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": "fictional reply"}}]}
    )


async def test_first_attempt_carries_idempotency_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install(monkeypatch, lambda r: _ok())
    reply = await llm.chat(_settings(), [{"role": "user", "content": "fictional"}])
    assert reply == "fictional reply"
    assert len(seen) == 1
    assert "idempotency-key" in seen[0].headers
    assert len(seen[0].headers["idempotency-key"]) == 64


async def test_retries_after_503_carry_the_same_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 cold-load then a 200: two attempts, ONE key on both."""
    answers = iter([httpx.Response(503), _ok()])
    seen = _install(monkeypatch, lambda r: next(answers))
    reply = await llm.chat(_settings(), [{"role": "user", "content": "fictional"}])
    assert reply == "fictional reply"
    assert len(seen) == 2
    keys = [r.headers["idempotency-key"] for r in seen]
    assert keys[0] == keys[1]


async def test_retries_after_502_carry_the_same_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter([httpx.Response(502), httpx.Response(502), _ok()])
    seen = _install(monkeypatch, lambda r: next(answers))
    reply = await llm.chat(_settings(), [{"role": "user", "content": "fictional"}])
    assert reply == "fictional reply"
    assert len(seen) == 3
    keys = {r.headers["idempotency-key"] for r in seen}
    assert len(keys) == 1


async def test_transport_error_retry_carries_the_same_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("fictional reset", request=request)

    # First attempt fails at the transport, second succeeds: the handler
    # raises before recording, so install a wrapper that records both.
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ConnectError("fictional reset", request=request)
        return _ok()

    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(recording)
        return real(*args, **kwargs)

    monkeypatch.setattr(llm.httpx, "AsyncClient", factory)
    monkeypatch.setattr(llm.asyncio, "sleep", lambda _s: _noop())
    reply = await llm.chat(_settings(), [{"role": "user", "content": "fictional"}])
    assert reply == "fictional reply"
    assert len(seen) == 2
    assert seen[0].headers["idempotency-key"] == seen[1].headers["idempotency-key"]


async def test_same_request_same_key_different_request_different_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    handler = lambda r: _ok()  # noqa: E731

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(recording)
        return real(*args, **kwargs)

    monkeypatch.setattr(llm.httpx, "AsyncClient", factory)
    monkeypatch.setattr(llm.asyncio, "sleep", lambda _s: _noop())

    await llm.chat(_settings(), [{"role": "user", "content": "fictional one"}])
    await llm.chat(_settings(), [{"role": "user", "content": "fictional one"}])
    await llm.chat(
        _settings(), [{"role": "user", "content": "fictional two"}]
    )
    assert len(seen) == 3
    assert seen[0].headers["idempotency-key"] == seen[1].headers["idempotency-key"]
    assert seen[0].headers["idempotency-key"] != seen[2].headers["idempotency-key"]
