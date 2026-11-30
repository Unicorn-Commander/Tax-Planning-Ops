"""TPO-WH-1: ENTITLEMENT_CHECK_ENABLED must default to True in code.

An unset env must not silently skip the Ops-Center plan check (fail open).
An explicit false still turns it off.
"""
from __future__ import annotations

from app.core.config import Settings


def test_unset_env_defaults_to_true(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("ENTITLEMENT_CHECK_ENABLED", raising=False)
    assert Settings(_env_file=None).ENTITLEMENT_CHECK_ENABLED is True


def test_explicit_false_still_disables(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    assert Settings(_env_file=None).ENTITLEMENT_CHECK_ENABLED is False
