"""TPO-LR-C: the Garage upload must not freeze the event loop.

put_object used to call boto3 SYNCHRONOUSLY on the event loop with no
timeout and no retries bound, on the 1040-upload and plan-PDF paths: one
stalled Garage socket blocked every concurrent request in the worker. Now
the boto client is built with a botocore Config (connect/read timeouts, a
small retry cap) and the blocking call runs in asyncio.to_thread.

The fake S3 client below stalls with a BLOCKING sleep (like a hung socket).
The test asserts (a) the client config carries the bounds and (b) a
concurrent heartbeat task keeps ticking while the upload is stuck — proof
the loop is no longer held. No network, no credentials.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import boto3
import pytest

from app.core.config import Settings
from app.integrations.garage import put_object

_FICTIONAL_KEY = "fictional-key"
_FICTIONAL_VALUE = "fictional-secret"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        GARAGE_ACCESS_KEY=_FICTIONAL_KEY,
        GARAGE_SECRET_KEY=_FICTIONAL_VALUE,
        GARAGE_ENDPOINT="https://garage.example.com",
        GARAGE_BUCKET="fictional-bucket",
    )


async def test_stalled_s3_put_does_not_block_a_concurrent_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    class _StalledClient:
        def put_object(self, **kwargs: Any) -> None:
            calls["put"] = kwargs
            time.sleep(0.5)  # blocking stall: a hung socket, not an await

    def _fake_client(_service: str, **kwargs: Any) -> _StalledClient:
        calls["client"] = kwargs
        return _StalledClient()

    monkeypatch.setattr(boto3, "client", _fake_client)

    ticks = 0

    async def _heartbeat() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    heartbeat = asyncio.create_task(_heartbeat())
    try:
        stored = await put_object(
            key="fictional/blob.pdf",
            data=b"x",
            content_type="application/pdf",
            settings=_settings(),
        )
    finally:
        heartbeat.cancel()

    assert stored.encrypted
    assert calls["put"]["Key"] == "fictional/blob.pdf"

    # The loop kept running while the upload was stuck in its worker thread.
    assert ticks >= 10, f"event loop was blocked: only {ticks} heartbeat ticks"

    # And the client was built with the timeout/retry bounds.
    cfg = calls["client"]["config"]
    assert cfg.connect_timeout == 5
    assert cfg.read_timeout == 30
    assert cfg.retries["max_attempts"] == 3
