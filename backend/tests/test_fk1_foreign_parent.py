"""TPO-FK-1: a parent id from ANOTHER workspace is refused before every child
insert.

Postgres FK checks bypass RLS, so a parent id from workspace B is accepted when
workspace A writes a child row (client_id is globally unique, so A could even
block B's own profile). The guard is an RLS-scoped parent lookup in the
request's own session (the same template as strategies.add_client_strategy)
that raises LookupError before the insert, unconditionally; the routes map it
to 404 with the module's usual not-found detail.

Integration part (pytest.mark.integration, runs in CI's "migrate + RLS
integration test" step via `pytest -m integration` with TPO_TEST_DATABASE_URL
set, exactly like tests/test_rls_integration.py): the SERVICE functions are
driven with a REAL AsyncSession bound to workspace A (the app's own
async_session_maker + bind_session_context, the session context get_tenant_db
yields) while workspaces A and B are seeded as the app role under
set_config('app.current_workspace', ...). A parent id from B must raise
LookupError and leave the child table count for A unchanged; the same call
with A's own parent succeeds.

The route mapping (LookupError -> 404) is covered without a database: the
production app is built with the tenant DB dependency overridden and the
service under each route stubbed to raise LookupError, so each handler's
except-branch is what is asserted.
"""

from __future__ import annotations

import io
import os
from typing import Any
from uuid import UUID

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.db.session import bind_session_context
from app.main import create_app
from app.models.client import Client
from app.models.entity import BusinessEntity
from app.models.implementation import ImplementationTask, RealizedOutcome
from app.models.profile import ClientPlanningProfile
from app.models.strategy import ClientStrategy, StrategyLibrary
from app.models.tax_year import ClientTaxYear, ExtractedReturn
from app.schemas.entity import BusinessEntityIn
from app.schemas.extraction import ClientTaxYearCreate
from app.schemas.profile import PlanningProfileIn
from app.schemas.realized import RealizeIn
from app.schemas.tasks import TaskCreateIn
from app.services import entities as entities_service
from app.services import extraction as extraction_service
from app.services import profile as profile_service
from app.services import realized as realized_service
from app.services import tasks as tasks_service
from tests.helpers.upload_harness import env, install_boundary_stubs

pytestmark = pytest.mark.integration

DSN = os.environ.get("TPO_TEST_DATABASE_URL")

# A loop-LOCAL engine (the app's shared pool would hand one pooled asyncpg
# connection between test loops; a new engine per test keeps every connection
# on the loop that created it). The DSN is the app-role DSN from the
# environment: the test owns only the rows it inserts and wipes by
# workspace, never the schema.
def _test_engine() -> Any:
    dsn = DSN or "postgresql://none/none"
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    return create_async_engine(dsn)


def _test_session_maker(engine: Any) -> Any:
    return async_sessionmaker(bind=engine, expire_on_commit=False, autocommit=False, autoflush=False)


WS_A = "11111111-1111-1111-1111-1111111111aa"
WS_B = "22222222-2222-2222-2222-2222222222bb"
UC = "fictional-advisor"
SMALL_PDF = ("return.pdf", b"%PDF-1.4\n" + b"q" * 200, "application/pdf")


async def _require_dsn() -> None:
    if not DSN:
        pytest.skip("TPO_TEST_DATABASE_URL not set")


async def _seed(workspace: UUID, session: AsyncSession) -> dict[str, UUID]:
    """One workspaces row + one client + one client-tax-year + one strategy in
    ``workspace`` (the workspaces row is the client's FK target; the
    strategy_library row is the strategy's FK target)."""
    await session.execute(
        text(
            "INSERT INTO workspaces (id, name) VALUES (:id, :name) "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"id": workspace, "name": "Fictional Firm"},
    )
    client = Client(
        workspace_id=workspace,
        display_name="Fictional Client",
        filing_status_default="single",
        status="active",
    )
    session.add(client)
    await session.flush()
    tax_year = ClientTaxYear(
        workspace_id=workspace,
        client_id=client.id,
        tax_year=2026,
        role="base",
        filing_status="single",
    )
    session.add(tax_year)
    await session.flush()
    library = StrategyLibrary(
        workspace_id=workspace,
        name="Fictional strategy",
        category="fictional",
        description="Fictional strategy for this run",
        client_facing_copy="Fictional copy",
        savings_method="flat_rate",
        custom_rate=0.30,
        sort_order=0,
    )
    session.add(library)
    await session.flush()
    strategy = ClientStrategy(
        workspace_id=workspace,
        client_tax_year_id=tax_year.id,
        strategy_id=library.id,
        disposition="recommended",
        amount_cents=500_000,
        effective_rate_used=30,
        estimated_savings_cents=42_500,
        status_flag="explore",
    )
    session.add(strategy)
    await session.flush()
    return {
        "client": client.id,
        "tax_year": tax_year.id,
        "strategy": strategy.id,
    }


async def _tenant_session(workspace: str, maker: Any) -> AsyncSession:
    """A real session bound to ``workspace``, exactly the context
    get_tenant_db yields for the request (the app's own bind_session_context)."""
    session = maker()
    await bind_session_context(session, workspace, UC)
    return session


async def _count(session: AsyncSession, model: Any, column: Any, parent_id: UUID) -> int:
    count = await session.scalar(
        select(func.count()).select_from(model).where(column == parent_id)
    )
    return int(count or 0)


@pytest.fixture
async def seed() -> tuple[dict[str, UUID], dict[str, UUID]]:
    """Seed BOTH workspaces' parents as the app role (the DSN authenticates as
    the NOBYPASSRLS runtime role; the session GUC is the RLS scope), then wipe
    any rows a previous pytest run left behind in the shared CI database."""
    await _require_dsn()
    a: dict[str, UUID] = {}
    b: dict[str, UUID] = {}
    # Loop-LOCAL engines (see _test_engine): a fixture-scope async fixture is
    # re-entered from a fresh event loop per test, and a session whose
    # connection was created on an earlier loop deadlocks when the ORM
    # re-executes a statement on the new loop.
    wipe_engine = _test_engine()
    seed_engine = _test_engine()
    wipe_session = _test_session_maker(wipe_engine)()
    try:
        # The wipe runs as the app role with a GUC on EACH workspace: the
        # migration role is a SUPERUSER in CI and sees every RLS row, so an
        # owner-role DELETE would match nothing. It uses its OWN connection,
        # because workspaces's cmd=ALL self-isolation policy would block the
        # seed's re-insert of A's workspaces row once this connection's GUC
        # has been set to B. workspaces has no app-role DELETE policy, so the
        # (idempotent) workspaces rows are left alone.
        for ws in (WS_A, WS_B):
            await bind_session_context(wipe_session, ws, UC)
            for table in (
                "client_planning_profile",
                "business_entity",
                "implementation_task",
                "realized_outcome",
                "extracted_return",
                "client_tax_year",
                "client_strategy",
                "client",
            ):
                # table names come from the literal tuple above, never input.
                await wipe_session.execute(
                    text(f"DELETE FROM {table} WHERE workspace_id IN (:a, :b)"),  # noqa: S608
                    {"a": WS_A, "b": WS_B},
                )
        await wipe_session.commit()
    finally:
        await wipe_session.close()
        await wipe_engine.dispose()

    session = _test_session_maker(seed_engine)()
    try:
        await bind_session_context(session, WS_A, UC)
        a = await _seed(UUID(WS_A), session)
        await bind_session_context(session, WS_B, UC)
        b = await _seed(UUID(WS_B), session)
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
        await seed_engine.dispose()
    return a, b


@pytest.fixture
async def session_a(seed: tuple[dict[str, UUID], dict[str, UUID]]):
    """The workspace-A tenant session (bound exactly like get_tenant_db binds
    it) plus a COMMITTED verification session for the post-condition counts:
    the uncommitted row the service added is only visible through the
    connection it was flushed on, and a second uncommitted read would block
    behind the first transaction."""
    await _require_dsn()
    engine = _test_engine()
    session = await _tenant_session(WS_A, _test_session_maker(engine))
    verifier = await _tenant_session(WS_A, _test_session_maker(engine))
    try:
        yield session, verifier
    finally:
        await session.rollback()
        await session.close()
        # CI runs this file BEFORE test_rls_integration, whose "workspace B
        # sees zero clients" assertion assumes a clean slate. Delete the rows
        # this file owns (both workspaces), per workspace, so the later file
        # starts clean. The app role has no DELETE policy on workspaces, so
        # the two idempotent workspaces rows are left (harmless: the rls test
        # re-inserts them ON CONFLICT DO NOTHING and counts only `client`).
        for ws in (WS_A, WS_B):
            await bind_session_context(verifier, ws, UC)
            for table in (
                "client_planning_profile",
                "business_entity",
                "implementation_task",
                "realized_outcome",
                "extracted_return",
                "client_tax_year",
                "client_strategy",
                "client",
            ):
                await verifier.execute(
                    text(f"DELETE FROM {table} WHERE workspace_id = :w"),  # noqa: S608
                    {"w": ws},
                )
            await verifier.commit()
        await verifier.close()
        await engine.dispose()


def _settings() -> Any:
    get_settings.cache_clear()
    return get_settings()


async def _fake_put_object(**_kwargs: Any) -> Any:
    from app.integrations.garage import StoredBlob

    return StoredBlob(key="fictional/blob.pdf", encrypted=False)


# ---------------------------------------------------------------------------
# Route 1: PUT /clients/{client_id}/planning-profile -> upsert_profile (Client)
# ---------------------------------------------------------------------------


async def test_profile_foreign_client_lookup_error_no_row(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    _a, b = seed
    session, _verifier = session_a
    with pytest.raises(LookupError):
        await profile_service.upsert_profile(
            session,
            workspace_id=UUID(WS_A),
            actor_uc_uid=UC,
            client_id=b["client"],
            payload=PlanningProfileIn(),
        )
    await session.rollback()
    assert await _count(_verifier, ClientPlanningProfile, ClientPlanningProfile.client_id, b["client"]) == 0


async def test_profile_own_client_succeeds(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, _b = seed
    session, verifier = session_a
    profile = await profile_service.upsert_profile(
        session,
        workspace_id=UUID(WS_A),
        actor_uc_uid=UC,
        client_id=a["client"],
        payload=PlanningProfileIn(primary_objective="maximize_retirement"),
    )
    assert profile.client_id == a["client"]
    await session.commit()
    assert await _count(verifier, ClientPlanningProfile, ClientPlanningProfile.client_id, a["client"]) == 1


# -----------------------------------------------------------------------
# Route 2: POST .../business-entities -> create_entity (ClientTaxYear parent)
# -----------------------------------------------------------------------


async def test_entity_foreign_tax_year_lookup_error_no_row(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    _a, b = seed
    session, _verifier = session_a
    with pytest.raises(LookupError):
        await entities_service.create_entity(
            session,
            workspace_id=UUID(WS_A),
            actor_uc_uid=UC,
            client_tax_year_id=b["tax_year"],
            payload=BusinessEntityIn(kind="schedule_c", name="Fictional LLC"),
            caller_bearer=None,
            caller_claims={},
            settings=_settings(),
        )
    await session.rollback()
    assert await _count(_verifier, BusinessEntity, BusinessEntity.client_tax_year_id, b["tax_year"]) == 0


async def test_entity_own_tax_year_succeeds(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, _b = seed
    session, verifier = session_a
    entity = await entities_service.create_entity(
        session,
        workspace_id=UUID(WS_A),
        actor_uc_uid=UC,
        client_tax_year_id=a["tax_year"],
        payload=BusinessEntityIn(kind="schedule_c", name="Fictional LLC"),
        caller_bearer=None,
        caller_claims={},
        settings=_settings(),
    )
    assert entity.client_tax_year_id == a["tax_year"]
    await session.commit()
    assert await _count(verifier, BusinessEntity, BusinessEntity.client_tax_year_id, a["tax_year"]) == 1


# ------------------------------------------------------------------
# Route 3: POST /client-tax-years -> create_tax_year (Client parent)
# ------------------------------------------------------------------


async def test_tax_year_foreign_client_lookup_error_no_row(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    _a, b = seed
    session, _verifier = session_a
    with pytest.raises(LookupError):
        await extraction_service.create_tax_year(
            session, UUID(WS_A),
            ClientTaxYearCreate(client_id=b["client"], tax_year=2027, filing_status="single"),
        )
    await session.rollback()
    assert await _count(_verifier, ClientTaxYear, ClientTaxYear.client_id, b["client"]) == 0


async def test_tax_year_own_client_succeeds(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, _b = seed
    session, verifier = session_a
    tax_year = await extraction_service.create_tax_year(
        session, UUID(WS_A),
        ClientTaxYearCreate(client_id=a["client"], tax_year=2027, filing_status="single"),
    )
    assert tax_year.client_id == a["client"]
    await session.commit()
    assert await _count(verifier, ClientTaxYear, ClientTaxYear.client_id, a["client"]) >= 1


# ------------------------------------------------------------------
# Route 4: POST .../documents/form-1040 -> upload_return_document
# (ClientTaxYear parent; the upload's boundaries stubbed as in the
# existing tests/helpers/upload_harness.py)
# ------------------------------------------------------------------


async def _upload(session: AsyncSession, client_tax_year_id: UUID, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    install_boundary_stubs(monkeypatch, ocr_result=None)
    monkeypatch.setattr(extraction_service, "put_object", _fake_put_object)
    upload = UploadFile(
        file=io.BytesIO(SMALL_PDF[1]), filename=SMALL_PDF[0],
        headers=Headers({"content-type": SMALL_PDF[2]}),
    )
    return await extraction_service.upload_return_document(
        session,
        workspace_id=UUID(WS_A),
        actor_uc_uid=UC,
        client_tax_year_id=client_tax_year_id,
        upload=upload,
        settings=_settings(),
    )


async def test_form1040_foreign_tax_year_lookup_error_no_row(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _a, b = seed
    session, _verifier = session_a
    with pytest.raises(LookupError):
        await _upload(session, b["tax_year"], monkeypatch)
    await session.rollback()
    assert await _count(_verifier, ExtractedReturn, ExtractedReturn.client_tax_year_id, b["tax_year"]) == 0


async def test_form1040_own_tax_year_succeeds(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, _b = seed
    session, verifier = session_a
    extracted = await _upload(session, a["tax_year"], monkeypatch)
    assert extracted.client_tax_year_id == a["tax_year"]
    await session.commit()
    assert await _count(verifier, ExtractedReturn, ExtractedReturn.client_tax_year_id, a["tax_year"]) == 1


# ------------------------------------------------------------------
# Route 5: POST .../tasks -> create_task (ClientStrategy parent; checked
# unconditionally, even when amount_cents is given and would skip the
# strategy's amount inheritance)
# ------------------------------------------------------------------


async def test_task_foreign_strategy_lookup_error_no_row(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, b = seed
    session, _verifier = session_a
    with pytest.raises(LookupError):
        await tasks_service.create_task(
            session,
            workspace_id=UUID(WS_A),
            client_tax_year_id=a["tax_year"],
            payload=TaskCreateIn(
                title="Fictional task", client_strategy_id=b["strategy"], amount_cents=777
            ),
        )
    await session.rollback()
    assert await _count(_verifier, ImplementationTask, ImplementationTask.client_tax_year_id, a["tax_year"]) == 0


async def test_task_own_strategy_succeeds(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, _b = seed
    session, verifier = session_a
    task = await tasks_service.create_task(
        session,
        workspace_id=UUID(WS_A),
        client_tax_year_id=a["tax_year"],
        payload=TaskCreateIn(title="Fictional task", client_strategy_id=a["strategy"]),
    )
    assert task.client_strategy_id == a["strategy"]
    await session.commit()
    assert await _count(verifier, ImplementationTask, ImplementationTask.client_tax_year_id, a["tax_year"]) == 1


# ------------------------------------------------------------------
# Route 6: POST .../realized -> reconcile (ClientStrategy parent; checked
# unconditionally, even with an explicit planned_savings_cents that would
# skip the strategy's estimate)
# ------------------------------------------------------------------


async def test_realized_foreign_strategy_lookup_error_no_row(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, b = seed
    session, _verifier = session_a
    with pytest.raises(LookupError):
        await realized_service.reconcile(
            session,
            workspace_id=UUID(WS_A),
            actor_uc_uid=UC,
            client_tax_year_id=a["tax_year"],
            payload=RealizeIn(
                realized_tax_year=2027,
                client_strategy_id=b["strategy"],
                planned_savings_cents=99_000,
            ),
        )
    await session.rollback()
    assert await _count(_verifier, RealizedOutcome, RealizedOutcome.client_tax_year_id, a["tax_year"]) == 0


async def test_realized_own_strategy_succeeds(
    seed: tuple[dict[str, UUID], dict[str, UUID]],
    session_a: tuple[AsyncSession, AsyncSession],
) -> None:
    a, _b = seed
    session, verifier = session_a
    outcome = await realized_service.reconcile(
        session,
        workspace_id=UUID(WS_A),
        actor_uc_uid=UC,
        client_tax_year_id=a["tax_year"],
        payload=RealizeIn(
            realized_tax_year=2027,
            client_strategy_id=a["strategy"],
            realized_savings_cents=40_000,
        ),
    )
    assert outcome.client_strategy_id == a["strategy"]
    assert outcome.planned_savings_cents == 42_500  # locked from the estimate
    await session.commit()
    assert await _count(verifier, RealizedOutcome, RealizedOutcome.client_tax_year_id, a["tax_year"]) == 1


# ------------------------------------------------------------------
# Route mapping: LookupError -> 404 in the three handlers added by this
# change (POST entity, POST tax year, POST form-1040 document). Production
# app, tenant DB dependency overridden, the service under the route stubbed
# to raise LookupError; no route-module rebinding, no database.
# ------------------------------------------------------------------


@pytest.fixture
def mapping_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    env(monkeypatch)
    get_settings.cache_clear()
    import app.api.entities as entities_api
    import app.api.returns as returns_api
    import app.core.auth as authmod

    async def _not_removed(*_args: object) -> bool:
        return False

    async def _is_member(*_args: object) -> bool:
        return True

    monkeypatch.setattr(authmod, "membership_is_removed", _not_removed)
    monkeypatch.setattr(authmod, "is_workspace_member", _is_member)

    async def _tenant_db(request: Request, settings: Any = None) -> Any:
        yield object()

    async def _create_entity_raises(*_args: Any, **_kwargs: Any) -> Any:
        raise LookupError("tax year not found")

    async def _create_tax_year_raises(*_args: Any, **_kwargs: Any) -> Any:
        raise LookupError("client not found")

    async def _upload_raises(*_args: Any, **_kwargs: Any) -> Any:
        raise LookupError("tax year not found")

    monkeypatch.setattr(entities_api, "create_entity", _create_entity_raises)
    monkeypatch.setattr(returns_api, "create_tax_year", _create_tax_year_raises)
    monkeypatch.setattr(returns_api, "upload_return_document", _upload_raises)

    app = create_app()
    app.dependency_overrides[entities_api.get_tenant_db] = _tenant_db
    app.dependency_overrides[returns_api.get_tenant_db] = _tenant_db
    return TestClient(app, raise_server_exceptions=True)


def test_route_post_entity_lookup_error_is_404(mapping_client: TestClient) -> None:
    resp = mapping_client.post(
        f"/api/v1/clients/tax-years/{UUID(WS_B)}/business-entities",
        json=BusinessEntityIn(kind="schedule_c", name="Fictional LLC").model_dump(),
        headers={"Authorization": "Bearer fictional-bearer", "X-Workspace-Id": WS_A},
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "tax year not found"


def test_route_post_tax_year_lookup_error_is_404(mapping_client: TestClient) -> None:
    resp = mapping_client.post(
        "/api/v1/client-tax-years",
        json=ClientTaxYearCreate(
            client_id=UUID(WS_B), tax_year=2027, filing_status="single"
        ).model_dump(mode="json"),
        headers={"Authorization": "Bearer fictional-bearer", "X-Workspace-Id": WS_A},
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "client not found"


def test_route_post_form1040_lookup_error_is_404(mapping_client: TestClient) -> None:
    resp = mapping_client.post(
        f"/api/v1/client-tax-years/{UUID(WS_B)}/documents/form-1040",
        files={"file": SMALL_PDF},
        headers={"Authorization": "Bearer fictional-bearer", "X-Workspace-Id": WS_A},
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "tax year not found"
