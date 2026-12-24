"""TPO-FOUR-SMALL-1 (item 4): the MCP door refuses an over-cap body and an
over-cap batch.

The door (POST /api/v1/mcp) speaks JSON-RPC 2.0 over one HTTP body and
proxies tools/call to the loopback REST API. It carried no size or batch
limit of its own: the REST side of this app has no JSON body cap (its only
one is the 25 MB upload gate, which the JSON-only door never uses) and no
batch cap, so the door keeps the standing defaults: 1 MB (1,000,000 bytes)
per body and 20 calls per batch.

- A body over the cap is refused 413 before it is parsed, with the same JSON
  shape the REST upload gate uses for an over-cap body (a JSON-RPC error is
  impossible: the server cannot parse what it will not buffer).
- A batch over the cap is refused as ONE JSON-RPC invalid-request error (the
  answer the door already uses for malformed single messages) and NOTHING in
  the batch is dispatched.

The tests drive the real app (standalone bearer, no database, loopback
client stubbed to record every outbound call). All hosts are fictional.

Red on main: the door had no cap, so a 1 MB + 1 body answered 200 and a 21
call batch dispatched all 21 calls.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

_BEARER = "Bearer fictional-standalone-bearer"
MCP_PATH = "/api/v1/mcp"
MAX_BODY = 1_000_000
MAX_BATCH = 20


def _app(monkeypatch: pytest.MonkeyPatch, seen: list[dict[str, Any]]) -> TestClient:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    get_settings.cache_clear()

    from app.core import auth as authmod

    async def not_removed(*args: object) -> bool:
        """No database here: the caller has no removal on record (TPO-REMOVE-1)."""
        del args
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", not_removed)

    import app.api.mcp as mcp_door
    import app.mcp_proxy as mcp_proxy

    async def fake_execute(req: dict[str, Any], **kwargs: Any) -> Any:
        del kwargs
        seen.append(req)
        return {"ok": True}

    monkeypatch.setattr(mcp_proxy, "DEFAULT_API_URL", "http://mcp-door.test/api/v1")
    monkeypatch.setattr(mcp_proxy, "execute_request", fake_execute)
    monkeypatch.setattr(mcp_door, "DEFAULT_API_URL", "http://mcp-door.test/api/v1")
    monkeypatch.setattr(mcp_door, "execute_request", fake_execute)
    return TestClient(create_app())


def _post(client: TestClient, raw: bytes) -> Any:
    response = client.post(
        MCP_PATH,
        content=raw,
        headers={"Authorization": _BEARER, "Content-Type": "application/json"},
    )
    return response


def _raw_initialize(total_bytes: int) -> bytes:
    """A single JSON-RPC initialize whose serialized body is exactly
    ``total_bytes`` bytes long (padding inside protocolVersion)."""
    base_len = len(
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": ""}},
            separators=(",", ":"),
        )
    )
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "p" * (total_bytes - base_len)},
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    assert len(raw) == total_bytes
    return raw


def _batch(messages: list[dict[str, Any]]) -> bytes:
    return json.dumps(messages, separators=(",", ":")).encode()


def _save_memo_call(index: int) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": index,
        "method": "tools/call",
        "params": {
            "name": "save_memo",
            "arguments": {
                "tax_year_id": str(UUID(int=0x1000 + index)),
                "body_md": "x",
            },
        },
    }


def test_door_refuses_body_over_one_mb(monkeypatch: pytest.MonkeyPatch) -> None:
    """One byte past the cap: 413 with the upload-gate's JSON shape, before
    the body is parsed (red on main: the 1 MB + 1 body answered 200)."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    response = _post(client, _raw_initialize(MAX_BODY + 1))
    assert response.status_code == 413
    assert response.json() == {"detail": f"request body exceeds {MAX_BODY} bytes"}
    assert seen == []


def test_door_refuses_honest_oversized_body_from_content_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An honest body whose declared Content-Length is over the cap is
    refused 413 in the same shape before a single body byte is read (the
    streaming cap stays as the backstop for a lying header)."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    import app.api.mcp as mcp_door

    original_read = mcp_door._read_body
    read_calls = 0

    async def counting_read(request: object) -> object:
        nonlocal read_calls
        read_calls += 1
        return await original_read(request)

    monkeypatch.setattr(mcp_door, "_read_body", counting_read)

    response = _post(client, _raw_initialize(MAX_BODY + 1))
    assert response.status_code == 413
    assert response.json() == {"detail": f"request body exceeds {MAX_BODY} bytes"}
    assert read_calls == 0, "the declared size is checked before the body is read"
    assert seen == []


def test_door_accepts_body_at_exactly_one_mb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Boundary: exactly the cap is a normal request (the cap is exclusive)."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    response = _post(client, _raw_initialize(MAX_BODY))
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["serverInfo"]["name"]
    assert seen == []


def test_door_refuses_batch_over_twenty_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One call past the cap: the whole batch is refused as ONE JSON-RPC
    invalid-request error and nothing in it is dispatched (red on main: all
    21 save_memo calls went out)."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    response = _post(client, _batch([_save_memo_call(i) for i in range(MAX_BATCH + 1)]))
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict), "a refused batch is one error, not a list of results"
    assert body["jsonrpc"] == "2.0"
    assert body["id"] is None
    assert body["error"]["code"] == -32600
    assert body["error"]["message"] == f"batch exceeds {MAX_BATCH} calls"
    assert "result" not in body
    assert seen == [], f"stubbed client saw {len(seen)} outbound call(s)"


def test_door_refuses_over_cap_batch_of_notifications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap counts every message in the array, notification or request: an
    over-cap batch of notifications is refused too (red on main: it answered
    202)."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    notifications = [
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
        for _ in range(MAX_BATCH + 1)
    ]
    response = _post(client, _batch(notifications))
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, dict)
    assert body["error"]["code"] == -32600
    assert seen == []


def test_door_accepts_batch_of_exactly_twenty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary: exactly the cap is a normal batch, every call dispatched."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    response = _post(client, _batch([_save_memo_call(i) for i in range(MAX_BATCH)]))
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert len(body) == MAX_BATCH
    assert all(item["result"]["isError"] is False for item in body)
    assert len(seen) == MAX_BATCH


def test_small_requests_still_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard: a normal single request and a small batch are untouched by the
    caps."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    single = _post(
        client,
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode(),
    )
    assert single.status_code == 200
    assert single.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    batch = _post(
        client,
        json.dumps(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            ]
        ).encode(),
    )
    assert batch.status_code == 200
    assert len(batch.json()) == 2
