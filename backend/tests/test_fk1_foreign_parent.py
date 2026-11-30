"""TPO-FK-1: a parent id from ANOTHER workspace is refused (404) before every
child insert.

Postgres FK checks bypass RLS, so a parent id from workspace B is accepted when
workspace A writes a child row (client_id is globally unique, so A could even
block B's own profile). The guard is an RLS-scoped parent lookup in the
request's own session (db.get / select, the same template as
strategies.add_client_strategy) that 404s before the insert, unconditionally.

The harness reuses tests/helpers/upload_harness.py: ``env`` (standalone auth
env that mints claims with no network + no garage credentials) and
``install_boundary_stubs`` (storage / OCR / audit stubbed at the service's
import site). Each request gets its own REAL tenant session bound to the
chosen workspace (RLS on), driving the full production app (middleware ->
route -> service) against a scratch Postgres that ran the real alembic
migrations. Two workspaces (A and B) are seeded as rows in this run's scratch
database only; no network, no shared database.
"""

from __future__ import annotations

import asyncio
import os
import threading
from uuid import UUID

import anyio
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

import app.db.session as db_session
from app.core.auth import JWTAuthMiddleware
from app.db.session import async_session_maker, bind_session_context
from app.main import create_app
from app.models.client import Client
from app.models.entity import BusinessEntity
from app.models.implementation import ImplementationTask, RealizedOutcome
from app.models.profile import ClientPlanningProfile
from app.models.strategy import ClientStrategy
from app.models.tax_year import ClientTaxYear, ExtractedReturn
from app.schemas.entity import BusinessEntityIn
from app.schemas.extraction import ClientTaxYearCreate
from app.schemas.profile import PlanningProfileIn
from app.schemas.realized import RealizeIn
from app.schemas.tasks import TaskCreateIn
from tests.helpers.upload_harness import env, install_boundary_stubs

# The scratch DB this run owns (created + migrated by the run's harness; the
# run owns it exclusively, so touching it is in-fence). Set BEFORE the app
# imports: app.db.session builds its engine from Settings() at import time.
DATABASE_URL = (  # noqa: S105
    "postgresql+asyncpg://tax_planning_ops_app:app_test_123@127.0.0.1:55444/tpo_fk1_5e953abb"
)
os.environ["DATABASE_URL"] = DATABASE_URL

# FastAPI 0.165's inspect.signature(eval_str=True) re-evaluates the endpoints'
# `from __future__ import annotations` strings against each ROUTE module's
# globals, so `db: AsyncSession = Depends(get_tenant_db)` in
# app/api/{clients,entities,plans,profile,realized,returns}.py resolves the
# name from that module. That name must bind to a Request-subclass dependency
# (annotated `Request`, not `AsyncSession`) or FastAPI treats `db` as a
# body/query field (422 "request required"); rebind.py applies that rebind in
# every process BEFORE the first create_app() (app.main imports the route
# modules and builds the routers at import time, before the FastAPI instance
# is constructed).
import tests._fk1_route_rebind  # noqa: E402, F401

# TestClient's portal factory creates a one-shot portal per request; the
# pooled connection remembers the loop it was created on, so a second request
# on a different loop gets 'attached to a different loop'. The harness
# therefore runs EVERYTHING on ONE persistent anyio portal (in a dedicated
# thread): the seed, the wipe, the row counts AND every request. The pooled
# connection is created on this portal's loop and reused by every later
# operation on the same loop — no cross-loop handoff anywhere.
_HARNESS_PORTAL: list[anyio.from_thread.BlockingPortal] = []
_HARNESS_READY = threading.Event()


async def _run_portal_main() -> None:
    async with anyio.from_thread.BlockingPortal() as portal:
        _HARNESS_PORTAL.append(portal)
        _HARNESS_READY.set()
        await portal.sleep_until_stopped()


_HARNESS_THREAD = threading.Thread(
    target=lambda: anyio.run(_run_portal_main, backend="asyncio"), daemon=True
)
_HARNESS_THREAD.start()
_HARNESS_READY.wait()


def _run(coro_or_fn: object) -> object:
    """Run a coroutine or a blocking function on the process-wide harness
    portal (see above). Coroutines are awaited; callables are called."""
    assert _HARNESS_PORTAL
    portal = _HARNESS_PORTAL[0]
    if asyncio.iscoroutine(coro_or_fn):
        return portal.call(lambda: _await_on_portal(coro_or_fn))
    if callable(coro_or_fn):
        return portal.call(coro_or_fn)
    raise TypeError(f"expected coroutine or callable, got {type(coro_or_fn)}")


async def _await_on_portal(coro: object) -> object:
    return await coro  # type: ignore[func-returns-value]


# pool_size=1, max_overflow=0: exactly one physical connection, handed to one
# session at a time (the middleware's PAT lookup and the tenant session never
# hold it concurrently — the harness runs requests sequentially and the PAT
# lookup is skipped).
db_session.engine = create_async_engine(
    DATABASE_URL,
    pool_size=1,
    max_overflow=0,
    json_serializer=db_session._json_serializer,  # type: ignore[attr-defined]
)
db_session.async_session_maker.configure(bind=db_session.engine)

WS_A = "aaaaaaaa-0000-0000-0000-0000000000a1"
WS_B = "bbbbbbbb-0000-0000-0000-0000000000b1"
UC = "fictional-advisor"
SMALL_PDF = ("return.pdf", b"%PDF-1.4\n" + b"q" * 200, "application/pdf")


class _Verifier:
    """Stands in for the Keycloak verifier (no network): mints claims for one
    fictional user whose authorized set is BOTH workspaces, so the
    middleware's claim path admits the X-Workspace-Id selection of either one
    (the real session's RLS then scopes the data per request)."""

    async def verify(self, token: str) -> dict[str, object]:
        return {
            "sub": UC,
            "uc_uid": UC,
            "scope": "taxplan:advisor",
            "workspace_id": WS_A,
            "workspaces": [
                {"workspaceId": WS_A},
                {"workspaceId": WS_B},
            ],
        }


def _seed(workspace: UUID) -> dict[str, UUID]:
    """One workspaces row + one client + one client-tax-year + one strategy in
    ``workspace`` (the workspaces row is the client's FK target; the
    strategy_library row is the strategy's FK target)."""

    async def _run() -> dict[str, UUID]:
        from sqlalchemy import text

        from app.models.strategy import StrategyLibrary

        async with async_session_maker() as session:
            await bind_session_context(session, str(workspace), UC)
            await session.execute(
                text(
                    "INSERT INTO workspaces (id, name) VALUES (:id, :name) "
                    "ON CONFLICT (id) DO NOTHING"
                ),
                {"id": workspace, "name": "Fictional Firm"},
            )
            await session.flush()
            library = StrategyLibrary(
                workspace_id=workspace,
                name="Fictional strategy",
                category="fictional",
                description="Fictional strategy for this run's scratch DB",
                client_facing_copy="Fictional copy",
                savings_method="flat_rate",
                custom_rate=0.30,
                sort_order=0,
            )
            session.add(library)
            await session.flush()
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
            await session.commit()
            return {
                "client": client.id,
                "tax_year": tax_year.id,
                "strategy": strategy.id,
            }

    return _run()


@pytest.fixture(scope="module")
def ids() -> tuple[dict[str, UUID], dict[str, UUID]]:
    return (_run(_seed(UUID(WS_A))), _run(_seed(UUID(WS_B))))


def _wipe() -> None:
    """Delete the seed rows so each test starts from the same clean slate
    (the "own" tests would otherwise pile on top of the previous test's
    rows, and the whole point is the exact row count)."""
    from sqlalchemy import text

    tables = (
        "client_planning_profile",
        "business_entity",
        "implementation_task",
        "realized_outcome",
        "extracted_return",
        "client_tax_year",
        "client_strategy",
        "client",
    )

    async def _inner() -> None:
        async with async_session_maker() as session:
            for table in tables:
                await session.execute(text(f"DELETE FROM {table}"))  # noqa: S608
            await session.commit()

    _run(_inner())


@pytest.fixture(autouse=True)
def _clean_db(ids):
    # Deterministic rows per test: the whole point is the exact row count. Wipe
    # the seed rows (including the parents the guards check) and re-seed so
    # every test starts from the same clean slate with BOTH workspaces' parents
    # present.
    _wipe()
    ids_a = _run(_seed(UUID(WS_A)))
    ids_b = _run(_seed(UUID(WS_B)))
    # Refresh the module-scoped ids fixture (it was seeded once at module
    # scope, before the first wipe).
    ids[0].clear()
    ids[0].update(ids_a)
    ids[1].clear()
    ids[1].update(ids_b)
    yield


def _count_rows(model: object, column: object, parent_id: UUID) -> int:
    """Row count for one parent id, under workspace A's RLS GUC (the workspace
    that attempted the cross-tenant write): 0 proves nothing was written."""

    async def _count() -> int:
        async with async_session_maker() as session:
            await bind_session_context(session, WS_A, UC)
            count = await session.scalar(
                select(func.count())
                .select_from(model)  # type: ignore[arg-type]
                .where(column == parent_id)  # type: ignore[arg-type]
            )
            return int(count or 0)

    return int(_run(_count()))


@pytest.fixture(name="tenant_client")
def tenant_client(monkeypatch: pytest.MonkeyPatch):
    """Production app; one REAL tenant session per request, bound to the
    workspace the test selects (RLS on, the same session the route uses).

    Reuses ``env`` + ``install_boundary_stubs`` (tests/helpers/upload_harness.
    py) for the standalone-auth env and the storage/OCR/audit stubs; the
    tenant DB dependency is overridden with a real RLS-bound session (the
    upload harness's FakeSession cannot answer the new parent lookups), and
    the JWT verifier + membership removal check are stubbed (no network).
    """
    from fastapi import Request
    from fastapi.testclient import TestClient

    import app.core.auth as authmod

    env(monkeypatch)
    install_boundary_stubs(monkeypatch, ocr_result=None)

    async def _not_removed(*_args: object) -> bool:
        return False

    monkeypatch.setattr(authmod, "membership_is_removed", _not_removed)
    # The verifier's claims already cover BOTH workspaces (workspace_id +
    # workspaces[]), so the middleware's claim fence admits the X-Workspace-Id
    # selection of either one. The membership FALLBACK below it (selected not
    # in claims -> is_workspace_member) is dead code for this user and stubbed
    # out anyway: it is a module-level reference the middleware resolved at
    # import time, and reaching it would open a pooled connection on the
    # request loop. RLS remains the real data fence (the whole point of this
    # test file).
    async def _is_member(*_args: object) -> bool:
        return True

    monkeypatch.setattr(authmod, "is_workspace_member", _is_member)
    monkeypatch.setattr(
        authmod,
        "JWTAuthMiddleware",
        lambda app, settings: JWTAuthMiddleware(app, settings, verifier=_Verifier()),
    )

    async def _tenant_db(request: Request) -> object:
        # Real implementation: the middleware already resolved the
        # X-Workspace-Id header into request.state.auth_context, so the
        # session is simply bound to that per-request context.
        from app.db.session import bind_session_context as _bind
        from app.db.session import get_auth_context

        ctx = get_auth_context(request)
        async with async_session_maker() as session:
            await _bind(session, str(ctx.workspace_id), ctx.uc_uid)
            yield session

    from fastapi import Request as _Request

    app = create_app()
    app.dependency_overrides[_Request] = _tenant_db
    client = TestClient(app, raise_server_exceptions=True)
    # Pin the TestClient's portal to the harness portal so every request runs
    # on the harness loop (the loop the pooled connection lives on). Without
    # this, TestClient's one-shot portal would run the ASGI app on a
    # different loop, and the pooled connection (created on the harness loop)
    # would be handed to that second loop -> 'attached to a different loop'.
    client.portal = _HARNESS_PORTAL[0]  # type: ignore[assignment]

    def go(workspace: str, method: str, path: str, **kw: object) -> object:
        # TestClient (httpx) is a BLOCKING client: it runs the ASGI app on a
        # portal loop of its own, inside the CALLING thread. The harness
        # drives the client from the HARNESS portal (the thread the pooled
        # connection lives on), so the ASGI app runs on the harness loop too —
        # no cross-loop handoff anywhere in the request.
        headers = dict(kw.pop("headers", {}))  # type: ignore[arg-type]
        headers["Authorization"] = "Bearer fictional-two-workspace-bearer"
        headers["X-Workspace-Id"] = workspace

        # The TestClient's portal is pinned to the harness portal (see above),
        # so the ASGI app runs on the harness loop — the same loop the pooled
        # connection lives on. The blocking client call is made from the TEST
        # thread (which blocks until the request completes); the TestClient's
        # portal (the harness portal) bridges into the harness loop to run the
        # ASGI app.
        return client.request(method, path, headers=headers, **kw)  # type: ignore[arg-type]

    return go


def test_profile_foreign_client_404_no_row(tenant_client, ids) -> None:
    """Route 1: PUT planning-profile with workspace B's client id -> 404, no
    profile row for that client in A."""
    _a, b = ids
    resp = tenant_client(
        WS_A,
        "PUT",
        f"/api/v1/clients/{b['client']}/planning-profile",
        json=PlanningProfileIn().model_dump(),
    )
    assert resp.status_code == 404, resp.text
    assert _count_rows(ClientPlanningProfile, ClientPlanningProfile.client_id, b["client"]) == 0


def test_profile_own_client_200(tenant_client, ids) -> None:
    a, _b = ids
    resp = tenant_client(
        WS_A,
        "PUT",
        f"/api/v1/clients/{a['client']}/planning-profile",
        json=PlanningProfileIn(primary_objective="maximize_retirement").model_dump(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["client_id"] == str(a["client"])


def test_entity_foreign_tax_year_404_no_row(tenant_client, ids) -> None:
    """Route 2: POST business-entities under workspace B's tax year -> 404, no
    entity row for that tax year in A."""
    _a, b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/clients/tax-years/{b['tax_year']}/business-entities",
        json=BusinessEntityIn(kind="schedule_c", name="Fictional LLC").model_dump(),
    )
    assert resp.status_code == 404, resp.text
    assert _count_rows(BusinessEntity, BusinessEntity.client_tax_year_id, b["tax_year"]) == 0


def test_entity_own_tax_year_201(tenant_client, ids) -> None:
    a, _b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/clients/tax-years/{a['tax_year']}/business-entities",
        json=BusinessEntityIn(kind="schedule_c", name="Fictional LLC").model_dump(),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["client_tax_year_id"] == str(a["tax_year"])


def test_tax_year_foreign_client_404_no_row(tenant_client, ids) -> None:
    """Route 3: POST /client-tax-years with workspace B's client_id -> 404, no
    tax-year row for that client in A."""
    _a, b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        "/api/v1/client-tax-years",
        json=ClientTaxYearCreate(
            client_id=b["client"], tax_year=2027, filing_status="single"
        ).model_dump(mode="json"),
    )
    assert resp.status_code == 404, resp.text
    assert _count_rows(ClientTaxYear, ClientTaxYear.client_id, b["client"]) == 0


def test_tax_year_own_client_201(tenant_client, ids) -> None:
    a, _b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        "/api/v1/client-tax-years",
        json=ClientTaxYearCreate(
            client_id=a["client"], tax_year=2027, filing_status="single"
        ).model_dump(mode="json"),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["client_id"] == str(a["client"])


def test_form1040_foreign_tax_year_404_no_row(tenant_client, ids) -> None:
    """Route 4: POST form-1040 under workspace B's tax year -> 404, no
    extracted-return row for that tax year in A (the parent check only; the
    rest of the upload is the TPO-UP-1 lane's code)."""
    _a, b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/client-tax-years/{b['tax_year']}/documents/form-1040",
        files={"file": SMALL_PDF},
    )
    assert resp.status_code == 404, resp.text
    assert _count_rows(ExtractedReturn, ExtractedReturn.client_tax_year_id, b["tax_year"]) == 0


def test_form1040_own_tax_year_201(tenant_client, ids) -> None:
    a, _b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/client-tax-years/{a['tax_year']}/documents/form-1040",
        files={"file": SMALL_PDF},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["client_tax_year_id"] == str(a["tax_year"])


def test_task_foreign_strategy_404_no_row(tenant_client, ids) -> None:
    """Route 5: POST task with workspace B's client_strategy_id (amount_cents
    left None, the shape that today skips the check) -> 404, no task row in A
    (when given, the strategy id must be checked)."""
    a, b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/plans/{a['tax_year']}/tasks",
        json=TaskCreateIn(
            title="Fictional task", client_strategy_id=b["strategy"]
        ).model_dump(mode="json"),
    )
    assert resp.status_code == 404, resp.text
    assert _count_rows(ImplementationTask, ImplementationTask.client_tax_year_id, a["tax_year"]) == 0


def test_task_own_strategy_201(tenant_client, ids) -> None:
    a, _b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/plans/{a['tax_year']}/tasks",
        json=TaskCreateIn(
            title="Fictional task", client_strategy_id=a["strategy"]
        ).model_dump(mode="json"),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["client_strategy_id"] == str(a["strategy"])
    assert resp.json()["amount_cents"] == 500_000  # inherited from the strategy


def test_realized_foreign_strategy_404_no_row(tenant_client, ids) -> None:
    """Route 6: POST realized with workspace B's client_strategy_id AND an
    explicit planned_savings_cents (today's shape that skips the strategy
    lookup) -> 404, no outcome row in A (checked unconditionally)."""
    a, b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/plans/{a['tax_year']}/realized",
        json=RealizeIn(
            realized_tax_year=2027,
            client_strategy_id=b["strategy"],
            planned_savings_cents=99_000,
        ).model_dump(mode="json"),
    )
    assert resp.status_code == 404, resp.text
    assert _count_rows(RealizedOutcome, RealizedOutcome.client_tax_year_id, a["tax_year"]) == 0


def test_realized_own_strategy_201(tenant_client, ids) -> None:
    a, _b = ids
    resp = tenant_client(
        WS_A,
        "POST",
        f"/api/v1/plans/{a['tax_year']}/realized",
        json=RealizeIn(
            realized_tax_year=2027,
            client_strategy_id=a["strategy"],
            realized_savings_cents=40_000,
        ).model_dump(mode="json"),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["client_strategy_id"] == str(a["strategy"])
    assert resp.json()["planned_savings_cents"] == 42_500  # locked from the estimate
