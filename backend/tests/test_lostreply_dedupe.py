"""TPO-LOSTREPLY-FIX-1/2/3: a retried or repeated request must not re-bill the LLM.

Kit's sweep (4e832d25 TPO-LOSTREPLY-SWEEP-1) found three places where the same
computation could pay the gateway twice:

* FIX-1: the strategist GET ran ``generate_strategist_memo`` (LLM ``chat``) on
  EVERY request and each call minted a fresh gateway Idempotency-Key, so a page
  load, refresh, proxy retry or a client retrying a lost reply re-billed. The
  authored memo is now cached per (workspace, tax_year) under a digest of the
  FULL authoring prompt plus the model (sha256 over LLM_TEXT_MODEL + "\\n" +
  _memo_prompt(...): client name, situation, return block, objectives block,
  trajectory summary, source documents, findings — NOT just the findings, per
  Kit's round-2 R1); a GET whose digest matches an existing memo is served
  from the cache (0 gateway calls).
* FIX-2: the POST /strategist/run replay guard (TPO-F92-CONFIRM) ran AFTER the
  LLM call. The guard's rule is unchanged (same run identity: latest snapshot +
  payload_hash over findings+memo); it is now decided BEFORE the authoring,
  because the memo for unchanged inputs is known from the FIX-1 cache.
* FIX-3: propose-plan and the streaming run billed per request with no client
  dedupe knob. An optional client ``Idempotency-Key`` header is now accepted;
  per Kit's round-2 R2 it is validated ([A-Za-z0-9._:-]{1,128}, else 400 with
  ZERO chat calls) and NEVER sent verbatim: the gateway receives the first 32
  hex of sha256 over ``tpo:{route}:{workspace}:{tax_year}:{client_key}``, so
  two workspaces picking the same header can never be handed each other's
  narrative while one workspace's retry still dedupes. Without a header the
  client keeps generating one random uuid4 per logical call, before the retry
  loop (llm.py's comment explains why the key must NOT be payload-derived).

All tests run without a network and without Postgres: the LLM ``chat`` is
stubbed and call-counted; the engine collaborators are stubbed at the service
boundary (same pattern as tests/test_strategist_stream.py); the gateway layer
uses httpx.MockTransport (same pattern as tests/test_llm_idempotency_key.py).
All people, hosts and amounts are fictional.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.services import memo as memo_svc
from app.services import strategist as strat

WS = uuid4()
TY = uuid4()
CLIENT_ID = uuid4()
SNAPSHOT_ID = uuid4()

MODEL_HOST = "llm-gateway.example.com"


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        LLM_GATEWAY_URL=f"https://{MODEL_HOST}", LLM_TEXT_MODEL="fictional-model"
    )


# --------------------------------------------------------------------------- #
# Shared DB-less harness for the strategist service (engine stubs at the
# service boundary; the LLM `chat` is counted, never reached).
# --------------------------------------------------------------------------- #
def _tax_year() -> SimpleNamespace:
    return SimpleNamespace(
        id=TY, client_id=CLIENT_ID, tax_year=2026, filing_status="mfj",
        source_documents=None,
    )


def _client() -> SimpleNamespace:
    return SimpleNamespace(display_name="Jordan Alvarez", primary_state="CA")


def _snapshot() -> SimpleNamespace:
    return SimpleNamespace(
        id=SNAPSHOT_ID, inputs={}, agi_cents=38_000_000,
        taxable_income_cents=35_000_000, total_tax_cents=5_000_000,
    )


def _comp() -> SimpleNamespace:
    return SimpleNamespace(
        total_tax_cents=5_000_000,
        federal=SimpleNamespace(
            agi_cents=38_000_000, taxable_income_cents=35_000_000,
            marginal_rate=Decimal("0.32"),
        ),
        se_tax_cents=0, qbi=None, amt=None, amt_cents=0,
    )


def _afake(value: Any):  # type: ignore[no-untyped-def]
    async def _f(*_a: Any, **_k: Any) -> Any:
        return value

    return _f


class _HarnessDb:
    """Answers exactly what the strategist service and the memo service read:
    ``get`` for the tax year / client, ``scalar`` for the memo cache (digest
    match), the latest StrategistRun and the latest snapshot id. The cache and
    run tables are plain in-memory lists (no import of the new model: the file
    must also run RED on main)."""

    def __init__(self) -> None:
        self.cache: list[Any] = []
        self.runs: list[Any] = []
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        cls = type(obj).__name__
        if cls == "StrategistMemoCache":
            self.cache.append(obj)
        elif cls == "StrategistRun":
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            self.runs.append(obj)

    async def flush(self) -> None:
        return None

    async def get(self, model: Any, _pk: Any) -> Any:
        name = getattr(model, "__name__", "")
        if name == "ClientTaxYear":
            return _tax_year()
        if name == "Client":
            return _client()
        return None

    async def scalar(self, stmt: Any, *_a: Any, **_k: Any) -> Any:
        name = getattr(stmt.column_descriptions[0]["entity"], "__name__", "")
        if name == "StrategistMemoCache":
            digest = _digest_filter_value(stmt)
            hits = [r for r in self.cache if r.inputs_digest == digest]
            return hits[-1] if hits else None
        if name == "StrategistRun":
            return self.runs[-1] if self.runs else None
        if name == "TaxSituationSnapshot":
            return SNAPSHOT_ID
        return None


def _digest_filter_value(stmt: Any) -> str | None:
    """Pull the bound value of the ``inputs_digest = <param>`` predicate out of
    a compiled select (the fake db is not SQLAlchemy, so it inspects the
    statement instead of executing it)."""
    crit = stmt.whereclause
    if crit is None:
        return None
    for child in crit.get_children():
        left = getattr(child, "left", None)
        if getattr(left, "name", None) == "inputs_digest":
            return getattr(child.right, "value", None)
    return None


@pytest.fixture()
def chat_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """Stub every engine/LLM collaborator ``_engine_state`` /
    ``generate_strategist_memo`` touches; return the LLM call log."""
    monkeypatch.setattr(strat, "_latest_snapshot", _afake(_snapshot()))
    monkeypatch.setattr(strat, "get_profile", _afake(None))
    monkeypatch.setattr(strat, "resolve_bracket_set", _afake(object()))
    monkeypatch.setattr(
        strat, "to_engine_config",
        lambda _bs: SimpleNamespace(standard_deduction_cents=3_220_000),
    )
    monkeypatch.setattr(strat, "Form1040Inputs", lambda **_kw: SimpleNamespace(
        qualified_dividends_cents=0, capital_gain_loss_cents=0,
        schedule_1_income_cents=0, itemized_deduction_cents=1_000_000,
        ira_taxable_cents=0,
        model_copy=lambda update=None: SimpleNamespace(schedule_1_income_cents=0),
    ))
    monkeypatch.setattr(strat, "list_entities", _afake([]))
    monkeypatch.setattr(strat, "business_for_comprehensive", lambda _e: (0, 0, []))
    monkeypatch.setattr(strat, "aggregate_for_comprehensive", lambda *a, **k: SimpleNamespace(
        corporate_tax_cents=0, state_corporate_tax_cents=0,
    ))
    monkeypatch.setattr(strat, "ComprehensiveInput", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(strat, "calculate_comprehensive", lambda *a, **k: _comp())
    monkeypatch.setattr(strat, "optimize_roth_conversion", lambda *a, **k: SimpleNamespace(
        recommended_conversion_cents=1_500_000, tax_cost_cents=480_000,
        effective_rate_on_conversion=Decimal("0.32"), bracket_ceiling_cents=39_000_000,
        irmaa_warning=None,
    ))
    monkeypatch.setattr(strat, "find_opportunities", lambda *a, **k: [])
    monkeypatch.setattr(strat, "calculate_irmaa", lambda *a, **k: SimpleNamespace(
        distance_to_next_cliff_cents=None, cliff_cost_annual_cents=0,
    ))
    monkeypatch.setattr(strat, "get_state_config", lambda *a, **k: None)
    monkeypatch.setattr(strat, "goal_aware_findings", lambda **k: [])
    monkeypatch.setattr(strat, "build_trajectory", _afake({"available": False}))
    for name in (
        "ss_config_for", "ctc_config_for", "amt_config_for", "se_config_for",
        "qbi_config_for", "scorp_config_for", "irmaa_config_for",
        "charitable_config_for", "corporate_config_for",
    ):
        monkeypatch.setattr(strat, name, lambda *_a, **_k: object())

    calls: list[list[dict[str, Any]]] = []

    async def _chat(_settings: Any, messages: list[dict[str, Any]], **_kw: Any) -> str:
        calls.append(messages)
        return f"MODEL MEMO v{len(calls)}"

    monkeypatch.setattr(strat, "chat", _chat)
    return calls


# --------------------------------------------------------------------------- #
# FIX-1: the GET path (generate_strategist_memo) must not re-bill unchanged
# inputs, and must re-bill when the inputs change.
# --------------------------------------------------------------------------- #
async def test_fix1_second_get_with_unchanged_inputs_bills_once(
    chat_calls: list[list[dict[str, Any]]],
) -> None:
    """Two strategist GETs with unchanged engine inputs: exactly ONE chat call,
    and the second response is byte-identical to the first (the cached memo is
    served, the response shape is unchanged)."""
    db = _HarnessDb()
    first = await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    second = await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 1, (
        f"unchanged inputs re-billed the LLM ({len(chat_calls)} chat calls)"
    )
    assert first["memo"] == "MODEL MEMO v1"
    assert second["memo"] == "MODEL MEMO v1"
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def _profile() -> SimpleNamespace:
    """A planning profile fake: only ``_objectives_block`` reads it (the
    goal-aware lever stub returns nothing), so it moves the PROMPT (objectives
    block) without touching the findings."""
    return SimpleNamespace(
        primary_objective="minimize_current_tax", retirement_target_year=2035,
        liquidity_event="none", liquidity_event_year=None,
        liquidity_event_amount_cents=None, charitable_intent="none",
        annual_giving_cents=None, estate_priority="none",
        planned_relocation_state=None, relocation_year=None,
        roth_preference="no_preference", risk_tolerance="moderate",
        cash_flow_sensitivity="low", education_funding=False,
        business_succession="none", notes="Wants a tax-free retirement.",
    )


async def test_fix1_changed_objectives_block_bills_a_fresh_memo(
    chat_calls: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: the digest covers the WHOLE prompt, not just the findings. Two GETs
    with everything equal: ONE chat call. Then the advisor edits the planning
    profile (findings unchanged — the goal stub returns nothing — but the
    objectives block inside the prompt changes): the next GET must pay the
    gateway again (2 calls), and a further unchanged GET stays at 2."""
    db = _HarnessDb()
    await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 1, "identical inputs re-billed the LLM"

    monkeypatch.setattr(strat, "get_profile", _afake(_profile()))
    third = await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 2, (
        "edited planning profile (changed objectives block, equal findings) "
        "served the stale memo instead of regenerating"
    )
    assert third["memo"] == "MODEL MEMO v2"
    fourth = await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 2, "unchanged edited inputs must hit the cache"
    assert fourth["memo"] == "MODEL MEMO v2"


async def test_fix1_changed_inputs_bill_a_fresh_memo(
    chat_calls: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET -> GET (1 call); then an engine input changes (a new opportunity with
    a different figure): the next GET has a new findings digest and must pay
    the gateway once more (2 calls total)."""
    db = _HarnessDb()
    await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 1

    monkeypatch.setattr(strat, "find_opportunities", lambda *a, **k: [SimpleNamespace(
        name="Max the 401(k)", category="retirement", illustrative_amount_cents=2_300_000,
        estimated_tax_savings_cents=736_000, marginal_rate_used=Decimal("0.32"),
        citation="IRC §402(g)", eligibility_note="Subject to plan limits.",
    )])
    third = await strat.generate_strategist_memo(
        db, workspace_id=WS, tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 2, "changed inputs must regenerate the memo"
    assert third["memo"] == "MODEL MEMO v2"
    assert third["memo_available"] is True


# --------------------------------------------------------------------------- #
# FIX-2: POST /strategist/run — the TPO-F92-CONFIRM replay guard must fire
# BEFORE the LLM call, so a replayed run bills nothing extra.
# --------------------------------------------------------------------------- #
async def test_fix2_replayed_run_bills_zero_extra_and_returns_previous(
    chat_calls: list[list[dict[str, Any]]],
) -> None:
    """First run pays once (1 chat). A replay of the same request (double-click,
    retried POST) must return the PREVIOUS run with ZERO extra chat calls: the
    guard's rule is unchanged (latest snapshot + payload_hash of findings+memo),
    it just runs before the authoring now."""
    db = _HarnessDb()
    first = await memo_svc.persist_strategist_run(
        db, workspace_id=WS, actor_uc_uid="advisor-1", tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 1
    assert first.id is not None

    second = await memo_svc.persist_strategist_run(
        db, workspace_id=WS, actor_uc_uid="advisor-1", tax_year_id=TY, settings=_settings()
    )
    assert len(chat_calls) == 1, (
        f"replayed run re-billed the LLM ({len(chat_calls)} chat calls)"
    )
    assert second.id == first.id
    assert len(db.runs) == 1  # no second run row, no second draft version


# --------------------------------------------------------------------------- #
# FIX-3: an optional client Idempotency-Key header is passed through to the
# gateway; without it, behaviour is unchanged (one fresh uuid4 per logical call).
# --------------------------------------------------------------------------- #
import httpx  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.integrations import llm as llm_mod  # noqa: E402
from app.services import planning_agent as pa  # noqa: E402
from app.services import strategist_stream as ss  # noqa: E402

CLIENT_KEY = "client-lostreply-key-9144acd9"


def _gateway_settings() -> Settings:
    return Settings(
        _env_file=None,
        LLM_GATEWAY_URL=f"https://{MODEL_HOST}",
        LLM_TEXT_MODEL="fictional-model",
    )


def _install_gateway(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """httpx.MockTransport (no network): record every gateway request."""
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "fictional reply"}}]}
        )

    real = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(recording)
        return real(*args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    return seen


def _patch_propose_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the engine/bracket collaborators propose_plan touches, so only the
    gateway leg is real (and mocked at the transport)."""
    monkeypatch.setattr(pa, "_latest_snapshot", _afake(_snapshot()))
    monkeypatch.setattr(pa, "resolve_bracket_set", _afake(object()))
    monkeypatch.setattr(
        pa, "to_engine_config", lambda _bs: SimpleNamespace(standard_deduction_cents=3_220_000)
    )
    monkeypatch.setattr(pa, "Form1040Inputs", lambda **_kw: SimpleNamespace())
    monkeypatch.setattr(pa, "find_opportunities", lambda *a, **k: [SimpleNamespace(
        name="Max the 401(k)", category="retirement", citation="IRC §402(g)",
        illustrative_amount_cents=2_300_000, estimated_tax_savings_cents=736_000,
        marginal_rate_used=Decimal("0.32"), eligibility_note="Subject to plan limits.",
        model_dump=lambda mode=None: {"name": "Max the 401(k)"},
    )])


async def test_fix3_chat_uses_the_caller_supplied_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install_gateway(monkeypatch)
    reply = await llm_mod.chat(
        _gateway_settings(), [{"role": "user", "content": "fictional"}],
        idempotency_key=CLIENT_KEY,
    )
    assert reply == "fictional reply"
    assert len(seen) == 1
    assert seen[0].headers["idempotency-key"] == CLIENT_KEY


async def test_fix3_two_propose_plan_calls_same_workspace_key_same_gateway_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2: the route hands the service the NAMESPACED key (never the raw
    header). Two propose-plan requests from ONE workspace with the same client
    Idempotency-Key: the gateway sees the SAME namespaced key on both calls
    (32 hex, not the raw header), so its own dedupe covers the retry."""
    _patch_propose_context(monkeypatch)
    seen = _install_gateway(monkeypatch)
    db = _HarnessDb()
    gateway_key = llm_mod.namespaced_idempotency_key("propose_plan", WS, TY, CLIENT_KEY)
    assert gateway_key != CLIENT_KEY and len(gateway_key) == 32
    await pa.propose_plan(
        db, workspace_id=WS, client_tax_year_id=TY,
        settings=_gateway_settings(), idempotency_key=gateway_key,
    )
    await pa.propose_plan(
        db, workspace_id=WS, client_tax_year_id=TY,
        settings=_gateway_settings(), idempotency_key=gateway_key,
    )
    assert len(seen) == 2
    keys = [r.headers["idempotency-key"] for r in seen]
    assert keys == [gateway_key, gateway_key]


def _route_ctx(workspace_id: Any) -> SimpleNamespace:
    return SimpleNamespace(workspace_id=workspace_id)


async def test_fix3_same_client_key_two_workspaces_two_gateway_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2: all TPO workspaces share ONE gateway key, so two workspaces sending
    the SAME client header must NOT be able to collide at the gateway: the
    route namespaces per workspace (and the same workspace + key stays
    identical so a retry still dedupes)."""
    from app.api import agents as agents_api

    captured: list[str | None] = []

    async def fake_propose_plan(_db: Any, **kw: Any) -> dict[str, object]:
        captured.append(kw.get("idempotency_key"))
        return {}

    monkeypatch.setattr(agents_api, "propose_plan", fake_propose_plan)
    ws_a, ws_b = uuid4(), uuid4()
    await agents_api.post_propose_plan(
        TY, None, CLIENT_KEY, _route_ctx(ws_a), None, _gateway_settings()
    )
    await agents_api.post_propose_plan(
        TY, None, CLIENT_KEY, _route_ctx(ws_b), None, _gateway_settings()
    )
    await agents_api.post_propose_plan(
        TY, None, CLIENT_KEY, _route_ctx(ws_a), None, _gateway_settings()
    )
    key_a1, key_b, key_a2 = captured
    assert key_a1 is not None and key_b is not None
    assert key_a1 != key_b, "two workspaces sent the same gateway key"
    assert key_a1 == key_a2, "same workspace + same client key must be stable"
    for key in (key_a1, key_b):
        assert key is not None and len(key) == 32 and key != CLIENT_KEY
        assert CLIENT_KEY not in str(key)
    # Exact R2 shape: first 32 hex of sha256 over
    # tpo:{route}:{workspace}:{tax_year}:{client_key}.
    expected = hashlib.sha256(
        f"tpo:propose_plan:{ws_a}:{TY}:{CLIENT_KEY}".encode()
    ).hexdigest()[:32]
    assert key_a1 == expected


@pytest.mark.parametrize("bad_key", ["has space", "semi;colon", "", "x" * 129, "unicode-\u00e9"])
async def test_fix3_bad_client_key_is_400_with_zero_chat_calls(
    monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    """R2: a header outside [A-Za-z0-9._:-]{1,128} is a 400 with a plain
    message, answered BEFORE anything bills (no service call, no gateway)."""
    from fastapi import HTTPException

    from app.api import agents as agents_api
    from app.api import stream as stream_api

    calls: list[str] = []

    async def never_propose(_db: Any, **_kw: Any) -> dict[str, object]:
        calls.append("propose")
        return {}

    def never_stream(_db: Any, **_kw: Any) -> Any:
        calls.append("stream")
        raise AssertionError("stream generator built for a rejected key")

    monkeypatch.setattr(agents_api, "propose_plan", never_propose)
    monkeypatch.setattr(stream_api, "stream_strategist_run", never_stream)
    with pytest.raises(HTTPException) as exc_info:
        await agents_api.post_propose_plan(
            TY, None, bad_key, _route_ctx(WS), None, _gateway_settings()
        )
    assert exc_info.value.status_code == 400
    with pytest.raises(HTTPException) as exc_info:
        await stream_api.post_strategist_stream(
            TY, bad_key, _route_ctx(WS), None, _gateway_settings()
        )
    assert exc_info.value.status_code == 400
    assert calls == []


async def test_fix3_without_header_behaviour_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No client header: today's behaviour is kept — llm.chat mints one random
    uuid4 (32 hex) per logical call, and distinct calls get distinct keys
    (never a payload-derived digest, see llm.py's comment)."""
    _patch_propose_context(monkeypatch)
    seen = _install_gateway(monkeypatch)
    db = _HarnessDb()
    await pa.propose_plan(db, workspace_id=WS, client_tax_year_id=TY,
                          settings=_gateway_settings())
    await pa.propose_plan(db, workspace_id=WS, client_tax_year_id=TY,
                          settings=_gateway_settings())
    assert len(seen) == 2
    keys = [r.headers["idempotency-key"] for r in seen]
    assert len(keys[0]) == 32 and len(keys[1]) == 32
    assert keys[0] != keys[1]


async def test_fix3_stream_run_forwards_the_client_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming run (SSE) bills the same chat path, so it must forward the
    client key to the author step verbatim."""
    monkeypatch.setattr(ss, "_latest_snapshot", _afake(_snapshot()))
    monkeypatch.setattr(ss, "get_profile", _afake(None))
    monkeypatch.setattr(ss, "resolve_bracket_set", _afake(object()))
    monkeypatch.setattr(
        ss, "to_engine_config", lambda _bs: SimpleNamespace(standard_deduction_cents=3_220_000)
    )
    monkeypatch.setattr(ss, "Form1040Inputs", lambda **_kw: SimpleNamespace(
        qualified_dividends_cents=0, capital_gain_loss_cents=0,
        schedule_1_income_cents=0, itemized_deduction_cents=1_000_000,
        ira_taxable_cents=0,
        model_copy=lambda update=None: SimpleNamespace(schedule_1_income_cents=0),
    ))
    monkeypatch.setattr(ss, "list_entities", _afake([]))
    monkeypatch.setattr(ss, "business_for_comprehensive", lambda _e: (0, 0, []))
    monkeypatch.setattr(ss, "ComprehensiveInput", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(ss, "calculate_comprehensive", lambda *a, **k: _comp())
    monkeypatch.setattr(ss, "optimize_roth_conversion", lambda *a, **k: SimpleNamespace(
        recommended_conversion_cents=0, tax_cost_cents=0,
        effective_rate_on_conversion=Decimal("0.32"), bracket_ceiling_cents=0,
        irmaa_warning=None,
    ))
    monkeypatch.setattr(ss, "find_opportunities", lambda *a, **k: [])
    monkeypatch.setattr(ss, "calculate_irmaa", lambda *a, **k: SimpleNamespace(
        distance_to_next_cliff_cents=None, cliff_cost_annual_cents=0,
    ))
    monkeypatch.setattr(ss, "get_state_config", lambda *a, **k: None)
    monkeypatch.setattr(ss, "goal_aware_findings", lambda **k: [])
    monkeypatch.setattr(ss, "build_trajectory", _afake({"available": False}))
    for name in (
        "ss_config_for", "ctc_config_for", "amt_config_for", "se_config_for",
        "qbi_config_for", "scorp_config_for", "irmaa_config_for",
        "charitable_config_for", "corporate_config_for",
    ):
        monkeypatch.setattr(ss, name, lambda *_a, **_k: object())

    captured: dict[str, Any] = {}

    async def _spy(*_a: Any, **kw: Any) -> str:
        captured.update(kw)
        return "streamed memo"

    monkeypatch.setattr(ss, "_author_memo", _spy)
    db = _HarnessDb()
    events = [
        e async for e in ss.stream_strategist_run(
            db, workspace_id=WS, tax_year_id=TY, settings=_settings(),
            idempotency_key=CLIENT_KEY,
        )
    ]
    assert events[-1]["type"] == "done"
    assert captured.get("idempotency_key") == CLIENT_KEY
