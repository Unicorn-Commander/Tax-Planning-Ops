"""DB-less harness that runs the PRODUCTION 1040 upload path (TPO-UP-1 / SW-1).

CI's plain ``pytest`` step runs with NO database, so the upload tests must open
no Postgres connection. They still must exercise the real code, so this harness
runs the production ``app.api.returns.upload_return_document`` (via the real
endpoint) with only the OUTER boundaries replaced by small fakes:

  * the tenant database session — the ONLY FastAPI dependency overridden
    (``get_tenant_db`` -> a tiny in-memory ``FakeSession``);
  * object storage — ``put_object`` (no boto3 / network);
  * OCR / HTTP — ``extract_1040`` (returns the test's payload);
  * the audit write — ``append_audit_event`` (no DB).

Everything between those boundaries (the endpoint, the status mapping, the
chunked read with the running cap, the WARNING log, the field rows) is the real
production code. No network, no Postgres.
"""
from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.integrations.garage import StoredBlob
from app.main import create_app
from app.models.tax_year import ClientTaxYear, ExtractedField, ExtractedReturn

MAX_UPLOAD_BYTES = 25_000_000  # backend/app/core/config.py default
# The standalone verifier mints claims for this managed workspace.
WS = "00000000-0000-0000-0000-000000000001"
AUTH = {"Authorization": "Bearer fictional-mcp-bearer", "X-Workspace-Id": WS}


def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standalone auth env (mints claims, no network) + no garage credentials."""
    monkeypatch.setenv("ENV", "test")
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.taxplanningops.example")
    monkeypatch.setenv("ENTITLEMENT_CHECK_ENABLED", "false")
    monkeypatch.delenv("GARAGE_ACCESS_KEY", raising=False)
    monkeypatch.delenv("GARAGE_SECRET_KEY", raising=False)
    import app.core.auth as authmod

    async def _not_removed(*_args: object) -> bool:
        """No database here: the caller has no removal on record (TPO-REMOVE-1
        added this check to the request path; without the stub it opens a
        Postgres connection, which CI's plain pytest step does not have)."""
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", _not_removed)
    get_settings.cache_clear()


class FakeSession:
    """Minimal AsyncSession stand-in for the upload flow only.

    Supports exactly what ``upload_return_document`` / ``get_extracted_return``
    do: ``add`` records rows, ``flush`` applies the Python-side ``id`` default
    the way the DB would, and ``scalar`` returns the stored ExtractedReturn
    with its fields loaded (the ``selectinload`` the real query performs).
    """

    def __init__(self) -> None:
        self._added: list[Any] = []
        self._parent: Any = None

    def add(self, obj: Any) -> None:
        self._added.append(obj)

    async def get(self, model: Any, pk: Any) -> Any:
        """TPO-FK-1: the upload path's service now does an RLS-scoped parent
        lookup (``db.get(ClientTaxYear, ...)``) before the child insert. In
        this DB-less harness the "parent" is the in-memory row the caller is
        about to touch, so answer it from ``self._added`` when present and
        otherwise return a minimal stub (the upload flow only needs the
        lookup to succeed so the FK guard does not fire)."""
        if model is ClientTaxYear:
            for obj in self._added:
                if isinstance(obj, ClientTaxYear) and obj.id == pk:
                    return obj
            if self._parent is None:
                self._parent = ClientTaxYear(id=pk)
            return self._parent
        return None

    async def flush(self) -> None:
        for obj in self._added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()

    async def scalar(self, _stmt: Any) -> Any:
        ret = next((o for o in self._added if isinstance(o, ExtractedReturn)), None)
        if ret is None:
            return None
        ret.fields = sorted(
            (
                o
                for o in self._added
                if isinstance(o, ExtractedField) and o.extracted_return_id == ret.id
            ),
            key=lambda f: f.field_key,
        )
        return ret


def install_boundary_stubs(monkeypatch: pytest.MonkeyPatch, ocr_result: Any) -> None:
    """Replace storage / OCR / audit at their import site in the service."""
    import app.services.extraction as extraction_service

    async def _fake_put_object(**_kwargs: Any) -> StoredBlob:
        return StoredBlob(key="fictional/blob.pdf", encrypted=False)

    async def _fake_extract_1040(_blob: bytes, _settings: Any) -> Any:
        return ocr_result

    async def _fake_append_audit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(extraction_service, "put_object", _fake_put_object)
    monkeypatch.setattr(extraction_service, "extract_1040", _fake_extract_1040)
    monkeypatch.setattr(extraction_service, "append_audit_event", _fake_append_audit)


def build_client(monkeypatch: pytest.MonkeyPatch, ocr_result: Any) -> Any:
    """Production app + production handler; only the DB dependency is
    overridden (storage / OCR / audit stubbed). Returns a TestClient."""
    from fastapi.testclient import TestClient

    import app.api.returns as returns_api

    env(monkeypatch)
    install_boundary_stubs(monkeypatch, ocr_result)

    app = create_app()

    async def _override_tenant_db() -> Any:
        yield FakeSession()

    app.dependency_overrides[returns_api.get_tenant_db] = _override_tenant_db
    return TestClient(app, raise_server_exceptions=False)


def build_raw_app(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Production app for raw-ASGI driving (the 413 gate tests). The tenant DB
    dependency is overridden with a no-op so a request that somehow reached the
    route would not open a connection; the gate answers before it ever does."""
    import app.api.returns as returns_api

    env(monkeypatch)
    app = create_app()

    async def _override_tenant_db() -> Any:
        yield None

    app.dependency_overrides[returns_api.get_tenant_db] = _override_tenant_db
    return app


def upload_path() -> str:
    return f"/api/v1/client-tax-years/{uuid4()}/documents/form-1040"
