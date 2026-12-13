from __future__ import annotations

from fastapi import APIRouter, Depends

from app.core.auth import require_scopes
from app.core.config import get_settings
from app.integrations.control_plane import tpo_controls
from app.schemas.auth import AuthContext

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz(
    _ctx: AuthContext = Depends(require_scopes(("taxplan:advisor",))),
) -> dict[str, object]:
    # TPO-CONFIG-F5 (EO #188 / CO #72 shape): the boot controls line is the
    # log, /healthz is the query. Same dict, same booleans only: a ring can
    # check its control state without scraping logs, and the answer never
    # carries a secret or a URL value.
    return {"ok": True, "controls": tpo_controls(get_settings())}


@router.get("/livez", include_in_schema=False)
async def livez() -> dict[str, bool]:
    return {"ok": True}
