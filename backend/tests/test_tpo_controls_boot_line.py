"""TPO-CONFIG-F5: one INFO boot line (tpo_controls) with booleans only.

The helper tpo_controls(Settings) builds a dict of exactly eight booleans
describing the ring's control state at startup. It must never carry a value
of a secret or a URL: the test checks the exact key set, that every value
is a real bool, and that no string value (let alone a URL or a secret)
appears anywhere in the dict.
"""
from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.integrations.control_plane import tpo_controls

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


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "GARAGE_ACCESS_KEY": "fictional-access-key",
        "GARAGE_SECRET_KEY": "fictional-secret-key",
        "PDF_SERVICE_URL": "https://pdf.example.com",
        "ENTITLEMENT_CHECK_ENABLED": True,
        "STANDALONE_MODE": False,
        "LLM_GATEWAY_URL": "https://litellm.example.com/v1",
        "TPO_ALLOW_NO_STORAGE": False,
        "ENV": "prod",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def test_returns_exactly_the_expected_keys() -> None:
    """The helper returns exactly the eight documented keys, no more and no
    fewer."""
    assert set(tpo_controls(_settings()).keys()) == EXPECTED_KEYS


def test_every_value_is_a_bool() -> None:
    """Every value is a real bool (not a truthy string or int)."""
    controls = tpo_controls(_settings())
    assert controls
    for key, value in controls.items():
        assert isinstance(value, bool), f"{key} is not a bool: {value!r}"


def test_flags_map_to_booleans() -> None:
    """Each boolean reflects its setting (a full-true ring vs a dev ring)."""
    prod = tpo_controls(_settings())
    assert prod == {
        "storage_configured": True,
        "pdf_service_configured": True,
        "entitlement_check_enabled": True,
        "standalone_mode": False,
        "docs_enabled": False,
        "llm_configured": True,
        "allow_no_storage": False,
        "production": True,
    }
    dev = tpo_controls(
        _settings(
            GARAGE_ACCESS_KEY="",
            GARAGE_SECRET_KEY="",
            PDF_SERVICE_URL="",
            LLM_GATEWAY_URL="",
            TPO_ALLOW_NO_STORAGE=True,
            STANDALONE_MODE=True,
            ENTITLEMENT_CHECK_ENABLED=False,
            ENV="dev",
        )
    )
    assert dev == {
        "storage_configured": False,
        "pdf_service_configured": False,
        "entitlement_check_enabled": False,
        "standalone_mode": True,
        "docs_enabled": True,
        "llm_configured": False,
        "allow_no_storage": True,
        "production": False,
    }


def test_no_url_or_secret_looking_value() -> None:
    """Never a value of a secret or a URL: no string value of any kind
    (URLs and secrets are the things this line must not carry)."""
    controls = tpo_controls(
        _settings(
            GARAGE_SECRET_KEY="super-secret-do-not-log",  # noqa: S106 - test fixture
            PDF_SERVICE_URL="https://pdf.example.com/render",
            LLM_GATEWAY_URL="https://litellm.example.com/v1",
            KEYCLOAK_CLIENT_SECRET="kc-secret-do-not-log",  # noqa: S106 - test fixture
        )
    )
    assert not any(isinstance(value, str) for value in controls.values())
    rendered = repr(controls)
    assert "http" not in rendered
    assert "secret" not in rendered.lower()
