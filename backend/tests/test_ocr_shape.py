"""TPO-SW-1 (R3-3 / R3-5): the OCR microservice response is shape-validated,
and a page the VLM fallback reads is removed from page_errors.

R3-3: ``_ocr_service_text`` must treat a malformed OCR-service response (a JSON
array, null, a bare string, or an object whose ``text`` is the wrong type) as a
PAGE FAILURE with a reason — never a 500 — and must never log document content.

R3-5: when the VLM fallback transcribes a page the OCR service failed, the
resulting extraction is complete (page_errors cleared); page_errors survive only
when no tier read the page.

No network: httpx and the LLM helpers are stubbed at the module boundary.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.config import Settings
from app.integrations import ocr_qwenvl


class _FakeResponse:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class _FakeClient:
    """AsyncClient stand-in returning one canned payload per post()."""

    def __init__(self, payloads: list[Any]) -> None:
        self._payloads = payloads
        self._i = 0

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def post(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        payload = self._payloads[self._i]
        self._i += 1
        return _FakeResponse(payload)


def _settings() -> Settings:
    return Settings(_env_file=None, OCR_SERVICE_URL="http://ocr.example", LLM_TIMEOUT_SECONDS=5)


def _run_ocr(monkeypatch: pytest.MonkeyPatch, payloads: list[Any]) -> tuple[str, list[int]]:
    monkeypatch.setattr(ocr_qwenvl.httpx, "AsyncClient", lambda **_kw: _FakeClient(payloads))
    return asyncio.run(ocr_qwenvl._ocr_service_text([b"png1", b"png2"], _settings()))


@pytest.mark.parametrize(
    "bad_payload",
    [[], None, "just a string", 123, {"text": 123}, {"text": None}],
)
def test_ocr_service_bad_shape_is_a_page_failure_not_a_500(
    monkeypatch: pytest.MonkeyPatch, bad_payload: Any
) -> None:
    """Every malformed shape fails BOTH pages (no exception escapes)."""
    text, page_errors = _run_ocr(monkeypatch, [bad_payload, bad_payload])
    assert text == ""
    assert page_errors == [1, 2]


def test_ocr_service_good_shape_extracts_text(monkeypatch: pytest.MonkeyPatch) -> None:
    text, page_errors = _run_ocr(
        monkeypatch, [{"text": "page one"}, {"text": "page two"}]
    )
    assert text == "page one\npage two"
    assert page_errors == []


def test_ocr_service_partial_failure_lists_only_failed_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text, page_errors = _run_ocr(monkeypatch, [{"text": "ok"}, ["bad"]])
    assert text == "ok"
    assert page_errors == [2]


def test_ocr_service_object_without_text_is_empty_not_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A well-formed object that simply omits ``text`` is empty text, not a
    page failure (the OCR service found nothing on that page)."""
    text, page_errors = _run_ocr(monkeypatch, [{"no_text": "x"}, {"no_text": "y"}])
    assert text == ""
    assert page_errors == []


def test_ocr_service_failure_log_has_no_document_content(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    needle = "SALARY-9999-DOC-TEXT"
    monkeypatch.setattr(
        ocr_qwenvl.httpx, "AsyncClient", lambda **_kw: _FakeClient([[needle], [needle]])
    )
    with caplog.at_level("WARNING", logger="tax_planning_ops.ocr"):
        asyncio.run(ocr_qwenvl._ocr_service_text([b"png"], _settings()))
    assert needle not in caplog.text


# ---- R3-5: VLM fallback clears page_errors; no tier keeps them ---------------


async def _extract_with(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ocr_text: str,
    ocr_page_errors: list[int],
    vision_text: str,
    structured: dict[str, Any] | None,
) -> dict[str, Any] | None:
    monkeypatch.setattr(ocr_qwenvl, "_pdf_text", lambda _b: "")
    monkeypatch.setattr(ocr_qwenvl, "_render_pages", lambda _b, _dpi, _m=3: [b"img"])
    monkeypatch.setattr(ocr_qwenvl, "llm_enabled", lambda _s: True)

    async def _fake_ocr(_images: Any, _settings: Any) -> tuple[str, list[int]]:
        return ocr_text, list(ocr_page_errors)

    async def _fake_vlm(_images: Any, _settings: Any) -> str:
        return vision_text

    async def _fake_structure(_text: str, _settings: Any) -> dict[str, Any] | None:
        return structured

    monkeypatch.setattr(ocr_qwenvl, "_ocr_service_text", _fake_ocr)
    monkeypatch.setattr(ocr_qwenvl, "_vlm_text", _fake_vlm)
    monkeypatch.setattr(ocr_qwenvl, "_structure_text", _fake_structure)

    settings = Settings(_env_file=None, OCR_QWENVL_ENABLED=True, OCR_SERVICE_URL="http://ocr.example")
    return await ocr_qwenvl.extract_1040(b"%PDF-1.4\n", settings)


def test_vlm_fallback_clears_page_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCR service failed page 1 but the VLM transcribed it and structuring
    produced fields: the result is complete (no page_errors)."""
    result = asyncio.run(
        _extract_with(
            monkeypatch,
            ocr_text="",
            ocr_page_errors=[1],
            vision_text="Wages 50000",
            structured={"f1040.line1z_wages": 50000},
        )
    )
    assert result is not None
    assert result.get("degraded") is not True
    assert "page_errors" not in result
    assert any(f["field_key"] == "f1040.line1z_wages" for f in result["fields"])


def test_no_tier_read_keeps_page_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCR failed page 1 and the VLM also produced nothing: the page failure
    is kept and the result is degraded (failed)."""
    result = asyncio.run(
        _extract_with(
            monkeypatch,
            ocr_text="",
            ocr_page_errors=[1],
            vision_text="",
            structured=None,
        )
    )
    assert result is not None
    assert result["degraded"] is True
    assert result["page_errors"] == [1]
