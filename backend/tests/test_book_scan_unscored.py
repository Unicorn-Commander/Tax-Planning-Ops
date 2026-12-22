"""TPO-SWALLOW-BOOKSCAN-1: unscored book rows sort last and say so.

GET /api/v1/agents/scan-book used to default an unscorable client's
opportunity score to that client's TOTAL TAX, so a snapshot the engine could
not re-evaluate ranked FIRST (total tax dwarfs modeled savings). Now an
unscored row carries score 0, ``opportunity_scored=False`` and an
``opportunity_error`` reason, sorts after every scored row, and the failure is
logged at WARNING naming the client id.

No database, no network: the opening query is a fake three-row result and the
bracket-config lookup is monkeypatched; the snapshot-error path (building
Form1040Inputs from a corrupt snapshot) is the real production code.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

import app.services.book_scan as book_scan
from app.services.book_scan import scan_book


def _client_row(
    name: str, inputs: dict[str, Any], total_tax_cents: int
) -> tuple[Any, Any, Any]:
    return (
        SimpleNamespace(id=uuid4(), display_name=name),
        SimpleNamespace(id=uuid4(), tax_year=2026, filing_status="single"),
        SimpleNamespace(
            inputs=inputs, total_tax_cents=total_tax_cents, effective_rate="0.2"
        ),
    )


class _ScanDb:
    """Three (client, tax_year, snapshot) rows in the query's total-tax order;
    Bob's snapshot is corrupt (wages not an int), so re-evaluating it raises."""

    def __init__(self) -> None:
        self.alice = _client_row("Alice Example", {"wages_cents": 5000}, 100000)
        self.bob = _client_row("Bob Example", {"wages_cents": "not-a-number"}, 900000)
        self.cara = _client_row("Cara Example", {"wages_cents": 9000}, 300000)
        self.rows = [self.bob, self.cara, self.alice]

    async def execute(self, _stmt: Any) -> Any:
        return SimpleNamespace(all=lambda: list(self.rows))


def _fake_opportunities(inputs: Any, _config: Any) -> list[Any]:
    savings = int(getattr(inputs, "wages_cents", 0))
    return [
        SimpleNamespace(
            code="FAKE",
            name="Fake strategy",
            category="retirement",
            estimated_tax_savings_cents=savings,
            illustrative_amount_cents=100000,
        )
    ]


async def _run_scan(
    monkeypatch: pytest.MonkeyPatch, db: _ScanDb, *, bracket_set: Any = object()
) -> list[dict[str, Any]]:
    async def _resolve(*_args: Any, **_kwargs: Any) -> Any:
        return bracket_set

    monkeypatch.setattr(book_scan, "resolve_bracket_set", _resolve)
    monkeypatch.setattr(book_scan, "to_engine_config", lambda _set: object())
    monkeypatch.setattr(book_scan, "find_opportunities", _fake_opportunities)
    return await scan_book(db, uuid4())  # type: ignore[arg-type]


async def test_unscored_snapshot_sorts_last_with_zero_score_and_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = _ScanDb()
    with caplog.at_level(logging.WARNING, logger="app.services.book_scan"):
        rows = await _run_scan(monkeypatch, db)

    assert [r["client_name"] for r in rows] == ["Cara Example", "Alice Example", "Bob Example"]

    bob = rows[-1]
    assert bob["opportunity_scored"] is False
    assert bob["opportunity_score_cents"] == 0
    assert bob["opportunity_score_cents"] != db.bob[2].total_tax_cents
    assert isinstance(bob["opportunity_error"], str) and bob["opportunity_error"]
    assert bob["top_opportunities"] == []

    # Kit F454 T3: the UI-visible reason is plain staff language, never a raw
    # exception class name; the class belongs in the WARNING log line only.
    assert bob["opportunity_error"] == "snapshot could not be scored"
    for class_name in ("TypeError", "ValueError", "KeyError", "ValidationError"):
        assert class_name not in bob["opportunity_error"]

    scored = rows[:-1]
    assert all(r["opportunity_scored"] is True for r in scored)
    assert all(r["opportunity_error"] is None for r in scored)
    assert [r["opportunity_score_cents"] for r in scored] == [9000, 5000]

    warnings = [
        rec for rec in caplog.records
        if rec.levelno == logging.WARNING and str(db.bob[0].id) in rec.getMessage()
    ]
    assert warnings, "the snapshot error must be logged at WARNING naming the client id"
    # The exception class stays in the log: it names what really broke.
    assert "ValidationError" in warnings[0].getMessage()


async def test_missing_bracket_config_also_sorts_last_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = _ScanDb()
    async def _resolve_none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(book_scan, "resolve_bracket_set", _resolve_none)
    with caplog.at_level(logging.WARNING, logger="app.services.book_scan"):
        rows = await scan_book(db, uuid4())  # type: ignore[arg-type]

    assert rows and all(r["opportunity_scored"] is False for r in rows)
    assert all(r["opportunity_score_cents"] == 0 for r in rows)
    assert all(r["opportunity_error"] for r in rows)
    warned = {str(client.id) for client, _ty, _snap in db.rows}
    logged = " ".join(rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING)
    assert all(cid in logged for cid in warned)
