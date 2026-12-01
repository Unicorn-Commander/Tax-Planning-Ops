"""TPO-UPLOAD-2: PDF page cap, asyncio.to_thread, and timeout.

The blocking PDF operations (_pdf_text, _render_pages) must run in a
worker thread (asyncio.to_thread) so they don't block the event loop,
and must respect a configurable page cap and a wall-clock timeout.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.core.config import Settings
from app.integrations import ocr_qwenvl


def _settings(**kw: Any) -> Settings:
    defaults: dict[str, Any] = {
        "OCR_QWENVL_ENABLED": True,
        "OCR_MAX_PAGES": 5,
        "OCR_TIMEOUT_SECONDS": 2.0,
        "OCR_RENDER_DPI": 100,
    }
    defaults.update(kw)
    return Settings(_env_file=None, **defaults)


def test_render_pages_respects_max_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """_render_pages must not render more than max_pages pages."""

    class _FakePage:
        def __init__(self, n: int) -> None:
            self.n = n

        def get_pixmap(self, dpi: int) -> Any:
            class _Pix:
                def tobytes(self, fmt: str) -> bytes:
                    return b"png"
            return _Pix()

    class _FakeDoc:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def __iter__(self) -> Any:
            return iter(_FakePage(i) for i in range(50))

    class _FakeFitz:
        @staticmethod
        def open(stream: Any, filetype: str) -> _FakeDoc:
            return _FakeDoc()

    import sys
    import types

    fake_fitz = types.ModuleType("fitz")
    fake_fitz.open = _FakeFitz.open
    monkeypatch.setitem(sys.modules, "fitz", fake_fitz)

    result = ocr_qwenvl._render_pages(b"%PDF", dpi=100, max_pages=3)
    assert len(result) == 3


def test_pdf_text_runs_in_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """_pdf_text must be called via asyncio.to_thread (not inline)."""
    calls: list[str] = []

    def _fake_pdf_text(pdf_bytes: bytes) -> str:
        calls.append("pdf_text")
        return "hello"

    async def _fake_to_thread(func: Any, *args: Any) -> Any:
        calls.append(f"to_thread:{func.__name__}")
        return func(*args)

    monkeypatch.setattr(ocr_qwenvl, "_pdf_text", _fake_pdf_text)
    monkeypatch.setattr(ocr_qwenvl.asyncio, "to_thread", _fake_to_thread)
    monkeypatch.setattr(ocr_qwenvl, "_structure_text", _noop_structure)
    monkeypatch.setattr(ocr_qwenvl, "_render_pages", lambda *a, **k: [])
    monkeypatch.setattr(ocr_qwenvl, "llm_enabled", lambda _s: True)

    settings = _settings()
    asyncio.run(ocr_qwenvl.extract_1040(b"%PDF", settings))
    assert "to_thread:_fake_pdf_text" in calls


def test_pdf_text_timeout_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """A _pdf_text that exceeds the timeout must not hang; text is empty."""

    def _slow_pdf_text(pdf_bytes: bytes) -> str:
        time.sleep(5)
        return "too late"

    monkeypatch.setattr(ocr_qwenvl, "_pdf_text", _slow_pdf_text)
    monkeypatch.setattr(ocr_qwenvl, "_render_pages", lambda *a, **k: [])
    monkeypatch.setattr(ocr_qwenvl, "llm_enabled", lambda _s: True)

    settings = _settings(OCR_TIMEOUT_SECONDS=0.5)
    result = asyncio.run(ocr_qwenvl.extract_1040(b"%PDF", settings))
    assert result is not None
    assert result["degraded"] is True


def test_render_pages_timeout_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """A _render_pages that exceeds the timeout must not hang; images empty."""
    monkeypatch.setattr(ocr_qwenvl, "_pdf_text", lambda _b: "")

    def _slow_render(pdf_bytes: bytes, dpi: int, max_pages: int) -> list[bytes]:
        time.sleep(5)
        return []

    monkeypatch.setattr(ocr_qwenvl, "_render_pages", _slow_render)
    monkeypatch.setattr(ocr_qwenvl, "llm_enabled", lambda _s: True)

    settings = _settings(OCR_TIMEOUT_SECONDS=0.5)
    result = asyncio.run(ocr_qwenvl.extract_1040(b"%PDF", settings))
    assert result is not None
    assert result["degraded"] is True


def test_ocr_max_pages_config_default() -> None:
    """OCR_MAX_PAGES defaults to 10."""
    s = Settings(_env_file=None)
    assert s.OCR_MAX_PAGES == 10


def test_ocr_timeout_config_default() -> None:
    """OCR_TIMEOUT_SECONDS defaults to 120."""
    s = Settings(_env_file=None)
    assert s.OCR_TIMEOUT_SECONDS == 120.0


async def _noop_structure(_text: str, _settings: Any) -> dict[str, Any] | None:
    return None
