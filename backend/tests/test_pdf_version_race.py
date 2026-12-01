"""TPO-F92-PDF-VERSION: concurrent PDF generation must not produce
duplicate version numbers. The version query uses FOR UPDATE to
serialize concurrent inserts.
"""
from __future__ import annotations

import inspect

from app.services import pdf as pdf_service


def test_version_query_uses_for_update() -> None:
    """The version query in generate_plan_pdf must use FOR UPDATE to
    prevent a race where two concurrent generations both read the same
    max version and insert duplicate rows."""
    source = inspect.getsource(pdf_service.generate_plan_pdf)
    assert "with_for_update" in source, (
        "generate_plan_pdf must use .with_for_update() on the version "
        "query to serialize concurrent inserts"
    )


def test_version_query_selects_max_version() -> None:
    """The version query must select max(PlanDocument.version) scoped to
    the plan's client_tax_year_id."""
    source = inspect.getsource(pdf_service.generate_plan_pdf)
    assert "func.max(PlanDocument.version)" in source
    assert "client_tax_year_id" in source
