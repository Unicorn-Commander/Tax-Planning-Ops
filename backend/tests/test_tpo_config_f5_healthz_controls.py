"""TPO-CONFIG-F5: /healthz answers with the tpo_controls booleans.

The boot controls line (log_tpo_controls, one INFO record at startup)
was already on main; this is the query half of the same pattern (EO #188
/ CO #72 shape): the authenticated /healthz reports the ring's control
state as the same booleans, so a ring can check its state without
scraping logs, and the answer never carries a secret or a URL value.
/livez stays the bare process liveness probe.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.helpers.upload_harness import env

EXPECTED_KEYS = {
    "storage_configured",
    "pdf_service_configured",
    "entitlement_check_enabled",
    "standalone_mode",
    "docs_enabled",
    "llm_configured",
    "allow_no_storage",
    "production",
}


async def test_route_shape_is_ok_plus_the_controls_booleans() -> None:
    from app.api.health import healthz

    result = await healthz(_ctx=None)
    assert set(result) == {"ok", "controls"}
    assert result["ok"] is True
    controls = result["controls"]
    assert isinstance(controls, dict)
    assert set(controls) == EXPECTED_KEYS
    assert all(isinstance(value, bool) for value in controls.values())


def test_healthz_over_http_carries_the_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import create_app

    env(monkeypatch)
    client = TestClient(create_app())
    response = client.get(
        "/api/v1/healthz",
        headers={"Authorization": "Bearer fictional-standalone-bearer"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    # The exact control state of the standalone test ring (tests/helpers/
    # upload_harness.py env): no garage keys, no PDF service, door off,
    # standalone on, non-prod, no LLM gateway, no no-storage opt-out.
    assert body["controls"] == {
        "storage_configured": False,
        "pdf_service_configured": False,
        "entitlement_check_enabled": False,
        "standalone_mode": True,
        "docs_enabled": True,
        "llm_configured": False,
        "allow_no_storage": False,
        "production": False,
    }
    # Never a secret or a URL value: booleans only, nothing string-shaped.
    assert all(
        isinstance(value, bool) for value in body["controls"].values()
    )
    assert "http" not in str(body["controls"])
