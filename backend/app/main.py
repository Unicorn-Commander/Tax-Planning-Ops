from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.admin import router as admin_router
from app.api.agents import router as agents_router
from app.api.auth import router as auth_router
from app.api.clients import router as clients_router
from app.api.corporate import router as corporate_router
from app.api.demo import router as demo_router
from app.api.engagement import router as engagement_router
from app.api.entities import router as entities_router
from app.api.health import router as health_router
from app.api.intake import router as intake_router
from app.api.journal import router as journal_router
from app.api.lifecycle import router as lifecycle_router
from app.api.matrix import router as matrix_router
from app.api.mcp import router as mcp_router
from app.api.me import router as me_router
from app.api.memo import router as memo_router
from app.api.pats import router as pats_router
from app.api.pdf import router as pdf_router
from app.api.plans import router as plans_router
from app.api.profile import router as profile_router
from app.api.quarterly import router as quarterly_router
from app.api.realized import router as realized_router
from app.api.registry import router as registry_router
from app.api.returns import router as returns_router
from app.api.scenarios import router as scenarios_router
from app.api.strategies import router as strategies_router
from app.api.stream import router as stream_router
from app.api.tasks import router as tasks_router
from app.api.workspaces import router as workspaces_router
from app.core.auth import JWTAuthMiddleware
from app.core.config import Settings, get_settings
from app.core.log_redact import attach_redaction
from app.db.session import close_db
from app.integrations.control_plane import log_entitlement_config, log_tpo_controls
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.middleware.upload_cap import UploadCapMiddleware
from app.oauth_discovery import MCPPathCORSMiddleware, log_public_origin_config
from app.oauth_discovery import router as oauth_discovery_router
from app.services.tax_config import TaxBracketConfigError


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield
    await close_db()


def _configure_app_logging(settings: Settings) -> None:
    # TPO-SILENT-A-N2: plain uvicorn (docker-entrypoint.sh) never configures
    # the root logger, and Python's root defaults to WARNING, so every INFO
    # the app emits (the tpo_controls boot line above all) was silently
    # dropped. Pin the app logger to LOG_LEVEL (default INFO) so boot is
    # never silent. Unknown level names fall back to INFO.
    level = logging.getLevelName(settings.LOG_LEVEL.strip().upper())
    if not isinstance(level, int):
        level = logging.INFO
    app_logger = logging.getLogger("tax_planning_ops")
    app_logger.setLevel(level)
    # SB1 (r2): a level alone is not enough. Under plain uvicorn neither this
    # logger nor root carries a handler, so records fall through to
    # logging.lastResort, whose level is WARNING: the INFO boot line died
    # there anyway. When neither side has a handler, attach one stderr stream
    # handler here (once, idempotent across repeated create_app() calls).
    # Propagate stays as-is so a root handler added later by a deploy log
    # config still receives records; uvicorn's own loggers are untouched.
    if not app_logger.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(level)
        handler.setFormatter(
            logging.Formatter("%(levelname)s %(name)s %(message)s")
        )
        app_logger.addHandler(handler)
    # TPO-LOGLEAK-1: mask the sign-in code and other secrets on every handler
    # that can print them (uvicorn's handlers exist already under the
    # entrypoint, whose dictConfig runs before this import).
    attach_redaction(
        logging.getLogger("uvicorn.access"),
        logging.getLogger("uvicorn"),
        logging.getLogger("uvicorn.error"),
        app_logger,
    )
    # TPO-LOGLEAK-1b: these log request URLs at INFO.
    for noisy in ("httpx", "httpcore", "urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def create_app() -> FastAPI:
    settings = get_settings()
    _configure_app_logging(settings)
    log_entitlement_config(settings)
    # TPO-CONFIG-F5: one INFO boot line (booleans only) so the ring's control
    # state is visible at startup without a secret or URL in the log.
    log_tpo_controls(settings)
    # TPO-PRM-1: one WARNING when prod derives the MCP/PRM origin from
    # forwarded/Host headers because PUBLIC_BASE_URL is unset. Warn only.
    log_public_origin_config(settings)
    # Don't expose the full API surface (routes/models/examples) unauthenticated
    # in production for a PII-bearing tax product.
    docs_enabled = settings.ENV != "prod"
    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    # Middleware nesting (outermost -> innermost) is the REVERSE of the
    # add_middleware call order (first added runs innermost):
    #   MCPPathCORSMiddleware -> CORSMiddleware -> JWTAuthMiddleware
    #     -> UploadCapMiddleware -> routes
    # The 413 upload gate (TPO-UP-1, R5-2) runs AFTER JWT auth — an
    # unauthenticated caller must not make the server buffer a body (401 with
    # zero body bytes read) — but BEFORE the route parses multipart or opens a
    # tenant database, and INSIDE the CORS middleware so a refused upload
    # still carries the Access-Control-* headers a browser needs to read it.
    app.add_middleware(UploadCapMiddleware, cap=settings.MAX_UPLOAD_BYTES)
    app.add_middleware(JWTAuthMiddleware, settings=settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "X-Workspace-Id",
            "Mcp-Session-Id",
            "Mcp-Protocol-Version",
            "Last-Event-ID",
        ],
        expose_headers=["Mcp-Session-Id"],
    )
    # Outermost: MCP preflight and disallowed Origin are answered before auth.
    # Added last so Starlette runs it first.
    app.add_middleware(MCPPathCORSMiddleware)
    # Outermost of all (TPO-F90-NOSNIFF): every response — including the
    # 401/403/404/413 answers the auth and upload-cap middleware produce —
    # carries the nosniff / referrer / framing defenses.
    app.add_middleware(SecurityHeadersMiddleware)
    # Public OAuth metadata. JWTAuthMiddleware skips this prefix.
    app.include_router(oauth_discovery_router)
    app.include_router(agents_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    # Durable-token self-service (mint/list/revoke tpo_pat_*) + the HTTP MCP
    # door (POST /api/v1/mcp). Both sit behind JWTAuthMiddleware.
    app.include_router(pats_router, prefix="/api/v1")
    app.include_router(mcp_router, prefix="/api/v1")
    app.include_router(lifecycle_router, prefix="/api/v1")
    app.include_router(admin_router, prefix="/api/v1")
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(me_router, prefix="/api/v1")
    app.include_router(clients_router, prefix="/api/v1")
    app.include_router(profile_router, prefix="/api/v1")
    app.include_router(entities_router, prefix="/api/v1")
    # Entity-aware intake: the static "what documents do I need" guidance.
    app.include_router(intake_router, prefix="/api/v1")
    app.include_router(returns_router, prefix="/api/v1")
    app.include_router(plans_router, prefix="/api/v1")
    app.include_router(strategies_router, prefix="/api/v1")
    app.include_router(quarterly_router, prefix="/api/v1")
    app.include_router(pdf_router, prefix="/api/v1")
    # Phase 9 (additive): memo persistence/sign, scenario+EMR, tasks, realized,
    # the audit-journal read tail. Each resolves to the same engines the GUI and
    # MCP door use.
    app.include_router(memo_router, prefix="/api/v1")
    app.include_router(scenarios_router, prefix="/api/v1")
    app.include_router(tasks_router, prefix="/api/v1")
    app.include_router(realized_router, prefix="/api/v1")
    app.include_router(journal_router, prefix="/api/v1")
    # Wave 2 (the honest-notes backlog): agent registry + door stats, the
    # clients×strategies matrix, firm branding + advisory fee, and the
    # streaming strategist run (Console door 2).
    app.include_router(registry_router, prefix="/api/v1")
    app.include_router(matrix_router, prefix="/api/v1")
    app.include_router(engagement_router, prefix="/api/v1")
    app.include_router(stream_router, prefix="/api/v1")
    # Phase 10: real multi-workspace tenancy (a user's named workspaces + switch)
    # + opt-in demo data (a dedicated 'Sample Firm (demo)' workspace).
    app.include_router(workspaces_router, prefix="/api/v1")
    app.include_router(demo_router, prefix="/api/v1")
    # C-corp / 1120 standalone planning view (federal + state corp tax, AET,
    # double-tax, salary/dividend optimization).
    app.include_router(corporate_router, prefix="/api/v1")

    # TPO-MSD2-R1-1: a stored partial auxiliary_schedules override (a row that
    # predates the write gate) raises TaxBracketConfigError deep in every
    # compute path that loads the bracket config: clients analysis, corporate,
    # plans POST/PATCH, agents propose-plan + scan-book, matrix, the strategist
    # stream. None of those routes catches it, so it used to 500 with no
    # message body. One app-level handler turns it into a 409 whose JSON
    # detail names the missing/invalid keys, so the refusal to compute is
    # visible to the client instead of looking like a server crash. The admin
    # PUT write gate is unaffected: its route-local ValueError catch runs
    # first and still answers 422.
    @app.exception_handler(TaxBracketConfigError)
    async def tax_bracket_config_error_handler(
        _request: Request, exc: TaxBracketConfigError
    ) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    return app


app = create_app()
