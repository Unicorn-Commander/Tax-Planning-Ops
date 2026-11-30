"""TPO-UP-1 (MCP door): upload_return_document answers with the REST route.

The HTTP MCP door proxies JSON-RPC over one JSON body, so a multipart file
can never cross it: the tool used to fail obscurely at the loopback REST API
(multipart parse 422/500). It must instead answer with a clear message naming
the REST endpoint, stay listed in tools/list (not removed), and make no
outbound call. All subjects and hosts are fictional.
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import auth as authmod
from app.core.config import get_settings
from app.main import create_app

BASE_URL = "http://mcp-door.test/api/v1"
EXPECTED_ROUTE = "POST /api/v1/client-tax-years/{id}/documents/form-1040"


def _app(monkeypatch: Any, seen: list[dict[str, Any]]) -> TestClient:
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    get_settings.cache_clear()

    import app.mcp_proxy as mcp_proxy
    from app.api import mcp as mcp_door

    async def fake_execute(req: dict[str, Any], **kwargs: Any) -> Any:
        seen.append(req)
        return {"ok": True, "url": req["url"]}

    async def not_removed(*args: object) -> bool:
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", not_removed)
    monkeypatch.setattr(mcp_proxy, "DEFAULT_API_URL", BASE_URL)
    monkeypatch.setattr(mcp_proxy, "execute_request", fake_execute)
    monkeypatch.setattr(mcp_door, "DEFAULT_API_URL", BASE_URL)
    monkeypatch.setattr(mcp_door, "execute_request", fake_execute)
    app: FastAPI = create_app()
    return TestClient(app, raise_server_exceptions=False)


def _call(client: TestClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    response = client.post(
        "/api/v1/mcp",
        headers={"Authorization": "Bearer fictional-mcp-bearer"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200
    return response.json()["result"]


def test_upload_tool_answers_with_the_rest_route(monkeypatch: Any) -> None:
    """tools/call upload_return_document returns the REST-endpoint message
    and the stubbed loopback client sees no outbound call."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    result = _call(
        client,
        "tools/call",
        {"name": "upload_return_document", "arguments": {"id": "11111111-2222-4333-8444-555555555555"}},
    )
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "upload the file with the REST endpoint" in text, text
    assert EXPECTED_ROUTE in text, text
    assert seen == [], f"stubbed client saw {len(seen)} outbound call(s)"


def test_upload_tool_is_still_listed(monkeypatch: Any) -> None:
    """The tool is NOT removed: tools/list still advertises it."""
    seen: list[dict[str, Any]] = []
    client = _app(monkeypatch, seen)

    tools = _call(client, "tools/list", {})["tools"]
    names = [t["name"] for t in tools]
    assert "upload_return_document" in names
