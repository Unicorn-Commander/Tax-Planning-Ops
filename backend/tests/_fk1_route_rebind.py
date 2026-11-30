"""TPO-FK-1 test-harness only: rebind the 6 route modules' get_tenant_db to
fastapi.Request BEFORE app.main builds the routers.

FastAPI 0.165's inspect.signature(eval_str=True) re-evaluates the endpoints'
`from __future__ import annotations` strings against each ROUTE module's
globals, so `db: AsyncSession = Depends(get_tenant_db)` in
app/api/{clients,entities,plans,profile,realized,returns}.py resolves the name
from that module. A dependency annotated `AsyncSession` is not a Request
subclass, so FastAPI treats `db` as a body/query field (422 "request required");
a dependency annotated `Request` is injected and can be overridden via
app.dependency_overrides[Request]. This import must run BEFORE the first
create_app() in the process: app.main imports the route modules and builds the
FastAPI instance (router dependants) at import time.

Nothing in production imports this module; it exists solely for
tests/test_fk1_foreign_parent.py.
"""
from __future__ import annotations

import app.api.clients
import app.api.entities
import app.api.plans
import app.api.profile
import app.api.realized
import app.api.returns
from fastapi import Request

for _mod in (
    app.api.clients,
    app.api.entities,
    app.api.plans,
    app.api.profile,
    app.api.realized,
    app.api.returns,
):
    _mod.get_tenant_db = Request
