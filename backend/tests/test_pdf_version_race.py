"""TPO-F92-PDF-VERSION: concurrent PDF generation must not produce
duplicate version numbers. The parent ClientTaxYear row is locked with
FOR UPDATE before reading max(PlanDocument.version), serializing
concurrent inserts.
"""
from __future__ import annotations

import inspect

from app.services import pdf as pdf_service


def test_locks_parent_tax_year_row() -> None:
    """generate_plan_pdf must lock the ClientTaxYear parent row with
    FOR UPDATE before computing the next version. Locking the parent
    serializes all concurrent generations for the same tax year without
    requiring FOR UPDATE on an aggregate query (which PostgreSQL
    rejects)."""
    source = inspect.getsource(pdf_service.generate_plan_pdf)
    assert "ClientTaxYear" in source
    assert "with_for_update" in source
    lock_idx = source.index("with_for_update")
    parent_lock_segment = source[:lock_idx]
    assert "select(ClientTaxYear.id)" in parent_lock_segment
    assert "select(func.max" not in parent_lock_segment


def test_version_query_selects_max_version() -> None:
    """The version query must select max(PlanDocument.version) scoped to
    the plan's client_tax_year_id, WITHOUT FOR UPDATE (the parent row
    lock already serializes concurrent access)."""
    source = inspect.getsource(pdf_service.generate_plan_pdf)
    assert "func.max(PlanDocument.version)" in source
    assert "client_tax_year_id" in source
    max_idx = source.index("func.max(PlanDocument.version)")
    version_query_segment = source[max_idx : max_idx + 300]
    assert "with_for_update" not in version_query_segment
