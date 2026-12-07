"""TPO-LR-A: profile.notes is capped, end to end.

The advisor-notes field feeds the strategist LLM prompt verbatim
(services/strategist.py). Two bounds, one constant:

  * WRITE: an over-long notes value is refused with 422 by the production
    PUT planning-profile route (stored data is never silently truncated);
  * PROMPT ASSEMBLY: a legacy row stored before the cap existed is capped
    at assembly time with a visible marker, and the assembled prompt sent
    to the LLM never exceeds the prompt size cap.

No database, no network: the tenant DB dependency is overridden and the
LLM chat call is captured, not sent.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

import app.api.profile as profile_api
from app.main import create_app
from app.schemas.profile import PROFILE_NOTES_MAX_CHARS
from app.services import strategist as strategist_mod
from tests.helpers.upload_harness import AUTH, env

CLIENT_ID = str(uuid4())


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield object()

    app.dependency_overrides[profile_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def _put_notes(client: TestClient, notes: str) -> Any:
    return client.put(
        f"/api/v1/clients/{CLIENT_ID}/planning-profile",
        json={"notes": notes},
        headers=AUTH,
    )


def test_put_planning_profile_refuses_over_long_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    resp = _put_notes(client, "x" * (PROFILE_NOTES_MAX_CHARS + 1))
    assert resp.status_code == 422, resp.text


def test_put_planning_profile_accepts_notes_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)

    async def _upsert(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            id=uuid4(),
            workspace_id=UUID(AUTH["X-Workspace-Id"]),
            client_id=UUID(CLIENT_ID),
            primary_objective="no_preference",
            retirement_target_year=None,
            liquidity_event="none",
            liquidity_event_year=None,
            liquidity_event_amount_cents=0,
            charitable_intent="none",
            annual_giving_cents=0,
            estate_priority="none",
            planned_relocation_state=None,
            relocation_year=None,
            roth_preference="no_preference",
            risk_tolerance="moderate",
            cash_flow_sensitivity="medium",
            education_funding=False,
            business_succession="none",
            notes="x" * PROFILE_NOTES_MAX_CHARS,
        )

    monkeypatch.setattr(profile_api, "upsert_profile", _upsert)
    resp = _put_notes(client, "x" * PROFILE_NOTES_MAX_CHARS)
    assert resp.status_code == 200, resp.text


def _legacy_profile(notes: str) -> Any:
    return SimpleNamespace(
        id=uuid4(),
        workspace_id=UUID(AUTH["X-Workspace-Id"]),
        client_id=UUID(CLIENT_ID),
        primary_objective="no_preference",
        retirement_target_year=None,
        liquidity_event="none",
        liquidity_event_year=None,
        liquidity_event_amount_cents=0,
        charitable_intent="none",
        annual_giving_cents=0,
        estate_priority="none",
        planned_relocation_state=None,
        relocation_year=None,
        roth_preference="no_preference",
        risk_tolerance="moderate",
        cash_flow_sensitivity="medium",
        education_funding=False,
        business_succession="none",
        notes=notes,
    )


def test_get_returns_full_notes_of_a_legacy_over_cap_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TPO-LR r2-A: a row stored before the cap existed (5000 chars) must
    still load — the response model is unbounded, so GET answers 200 with
    the full notes and the advisor can shorten them."""
    client = _client(monkeypatch)
    legacy_notes = "L" * (PROFILE_NOTES_MAX_CHARS + 1000)

    async def _get_profile(*_args: Any, **_kwargs: Any) -> Any:
        return _legacy_profile(legacy_notes)

    monkeypatch.setattr(profile_api, "get_profile", _get_profile)
    resp = client.get(
        f"/api/v1/clients/{CLIENT_ID}/planning-profile", headers=AUTH
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["notes"] == legacy_notes


def test_put_still_refuses_notes_above_the_cap_of_5000_chars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    resp = _put_notes(client, "x" * 5000)
    assert resp.status_code == 422, resp.text


def test_objectives_block_caps_legacy_notes_with_a_marker() -> None:
    profile = SimpleNamespace(
        primary_objective="minimize_current_tax",
        retirement_target_year=None,
        liquidity_event="none",
        liquidity_event_year=None,
        liquidity_event_amount_cents=0,
        charitable_intent="none",
        annual_giving_cents=None,
        estate_priority="none",
        planned_relocation_state=None,
        relocation_year=None,
        roth_preference="no_preference",
        risk_tolerance="moderate",
        cash_flow_sensitivity="medium",
        education_funding=False,
        business_succession="none",
        notes="A" * (10 * PROFILE_NOTES_MAX_CHARS),
    )
    block = strategist_mod._objectives_block(profile)
    assert "truncated" in block
    assert "A" * (PROFILE_NOTES_MAX_CHARS + 1) not in block
    assert len(block) <= PROFILE_NOTES_MAX_CHARS + 500


def test_notes_at_the_cap_pass_through_the_block_untouched() -> None:
    notes = "B" * PROFILE_NOTES_MAX_CHARS
    profile = SimpleNamespace(
        primary_objective="no_preference",
        retirement_target_year=None,
        liquidity_event="none",
        liquidity_event_year=None,
        liquidity_event_amount_cents=0,
        charitable_intent="none",
        annual_giving_cents=None,
        estate_priority="none",
        planned_relocation_state=None,
        relocation_year=None,
        roth_preference="no_preference",
        risk_tolerance="moderate",
        cash_flow_sensitivity="medium",
        education_funding=False,
        business_succession="none",
        notes=notes,
    )
    block = strategist_mod._objectives_block(profile)
    assert notes in block
    assert "truncated" not in block


async def _capture_oversized_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    captured: list[str] = []

    async def _fake_chat(
        _settings: Any, messages: list[dict[str, str]], **_kwargs: Any
    ) -> str:
        captured.append(messages[0]["content"])
        return "memo"

    monkeypatch.setattr(strategist_mod, "chat", _fake_chat)
    monkeypatch.setattr(strategist_mod, "llm_enabled", lambda _settings: True)
    settings = SimpleNamespace(LLM_TEXT_MODEL="fictional-model")
    findings = [
        {
            "category": "retirement",
            "title": "Fill the current bracket with a Roth conversion",
            "recommended_action": "convert 25,000 dollars",
            "estimated_impact_cents": 4_200_000,
            "impact_kind": "savings",
            "citation": "IRC §408A",
            "caveat": "Pay the conversion tax from outside the IRA.",
        }
    ]
    await strategist_mod._author_memo(
        "Fictional Client",
        "situation",
        findings,
        settings,
        objectives_block="O" * (10 * strategist_mod._MAX_PROMPT_CHARS),
        trajectory_summary="T" * (5 * strategist_mod._MAX_PROMPT_CHARS),
        return_block="return block",
        source_documents_block="S" * (5 * strategist_mod._MAX_PROMPT_CHARS),
    )
    assert len(captured) == 1
    return captured[0]


async def test_oversized_context_keeps_findings_and_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TPO-LR r2-B: an over-long prompt must trim the free-text context,
    never the tail — the COMPUTED FINDINGS and the closing instruction are
    what make the memo authoritative, so they must survive the cap."""
    prompt = await _capture_oversized_prompt(monkeypatch)
    assert len(prompt) <= strategist_mod._MAX_PROMPT_CHARS
    assert prompt.endswith("Write the memo now.")
    assert "COMPUTED FINDINGS (authoritative):" in prompt
    assert "Fill the current bracket with a Roth conversion" in prompt
    assert "$42,000" in prompt
    assert strategist_mod._PROMPT_TRUNCATION_MARKER.strip() in prompt
    # The marker sits in the trimmed context, BEFORE the instruction tail.
    assert prompt.index(strategist_mod._PROMPT_TRUNCATION_MARKER.strip()) < prompt.index(
        "COMPUTED FINDINGS (authoritative):"
    )


async def test_assembled_prompt_never_exceeds_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[str] = []

    async def _fake_chat(
        _settings: Any, messages: list[dict[str, str]], **_kwargs: Any
    ) -> str:
        captured.append(messages[0]["content"])
        return "memo"

    monkeypatch.setattr(strategist_mod, "chat", _fake_chat)
    monkeypatch.setattr(strategist_mod, "llm_enabled", lambda _settings: True)
    settings = SimpleNamespace(LLM_TEXT_MODEL="fictional-model")
    findings = [
        {
            "category": "retirement",
            "title": "Roth",
            "recommended_action": "convert",
            "estimated_impact_cents": 100,
            "impact_kind": "savings",
            "citation": "IRC §408A",
            "caveat": "none",
        }
    ]
    huge_block = "C" * (10 * strategist_mod._MAX_PROMPT_CHARS)
    memo = await strategist_mod._author_memo(
        "Fictional Client",
        "situation",
        findings,
        settings,
        objectives_block=huge_block,
        trajectory_summary=None,
        return_block="return block",
    )
    assert memo == "memo"
    assert len(captured) == 1
    assert len(captured[0]) <= strategist_mod._MAX_PROMPT_CHARS
    assert strategist_mod._PROMPT_TRUNCATION_MARKER.strip() in captured[0]
