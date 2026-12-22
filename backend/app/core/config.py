from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    APP_NAME: str = "Tax-Planning-Ops"
    APP_VERSION: str = "0.2.0"
    ENV: Literal["dev", "test", "staging", "prod"] = "dev"
    DEBUG: bool = False
    # Level for the app logger ("tax_planning_ops"). Plain uvicorn leaves the
    # root logger at WARNING, which silently drops the INFO lines the app
    # emits (the tpo_controls boot line above all). Default INFO so boot is
    # never silent; set WARNING+ per ring to quiet it.
    LOG_LEVEL: str = "INFO"

    @field_validator("ENV", mode="before")
    @classmethod
    def _normalize_env(cls, value: str) -> str:
        # Accept common aliases ("production"/"development") and normalize to the
        # canonical set — deploy tooling/compose often passes the long form.
        return {"production": "prod", "development": "dev", "stage": "staging"}.get(
            str(value).lower(), str(value).lower()
        )

    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://tax_planning_ops_app:dev@localhost:55432/tax_planning_ops",
        description="Async DSN for the NOBYPASSRLS tax_planning_ops_app role.",
    )
    MIGRATION_DATABASE_URL: str | None = None

    WORKSPACE_GUC_NAME: str = "app.current_workspace"
    UC_UID_GUC_NAME: str = "app.uc_uid"

    KEYCLOAK_ISSUER: str = "https://auth.unicorncommander.ai/realms/uchub"
    KEYCLOAK_JWKS_URL: str = ""
    KEYCLOAK_CLIENT_ID: str = "tax-planning-ops"
    KEYCLOAK_CLIENT_SECRET: str = ""
    KEYCLOAK_AUDIENCE: str | None = None
    # Extra aud/azp values accepted in addition to KEYCLOAK_AUDIENCE and
    # KEYCLOAK_CLIENT_ID. Empty keeps the check fail-closed on those two.
    # Comma-separated. Used for dynamic OAuth client ids once they are known.
    KEYCLOAK_EXPECTED_AUDIENCES: Annotated[list[str], NoDecode] = []
    KEYCLOAK_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/keycloak/callback"
    FRONTEND_URL: str = "http://localhost:3000"
    # Public API origin (no path, no trailing slash). OAuth metadata uses it.
    # Empty: derive from X-Forwarded-Proto and Host. Set per ring; do not
    # hard-code a customer or dogfood hostname in code.
    PUBLIC_BASE_URL: str = ""
    # Browser origins allowed on /api/v1/mcp, added to CORS_ORIGINS and
    # FRONTEND_URL. Comma-separated.
    MCP_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = []
    # TPO-OA1-OWN-SCOPE-1: how the MCP door and the protected-resource metadata
    # treat Tax-Planning-Ops' own realm scope `mcp-tax-planning-ops` on sign-in
    # tokens: off | log | enforce. Default off (unchanged door and metadata);
    # unset, blank and unknown values all read as off (unknown warned once).
    # Before setting log or enforce, every registered AI client needs this app's
    # scope on the sign-in server; a client without it is refused with
    # invalid_scope at its next sign-in. Read at call time.
    TPO_MCP_OWN_SCOPE_MODE: str = "off"
    JWKS_CACHE_TTL_SECONDS: int = 300
    JWT_ALLOWED_ALGORITHMS: list[str] = ["RS256"]

    STANDALONE_MODE: bool = False
    STANDALONE_WORKSPACE_ID: str = "00000000-0000-0000-0000-000000000001"
    STANDALONE_USER_ID: str = "standalone-user"

    CORS_ORIGINS: list[str] = ["http://localhost:3000"]
    # TPO-WH-1: default ON. An unset env must not silently skip the
    # Ops-Center plan check; an explicit ENTITLEMENT_CHECK_ENABLED=false
    # still turns it off.
    ENTITLEMENT_CHECK_ENABLED: bool = True
    # Ops-Center origin (no path) that answers the tax_ops_access entitlement
    # for the caller's own bearer. Set per ring at release; no default, so a
    # dogfood ring never asks production. Empty with the check on = refuse all.
    OPS_CENTER_URL: str = ""

    MAX_UPLOAD_BYTES: int = 25_000_000  # 25 MB cap on uploaded 1040 PDFs

    GARAGE_ENDPOINT: str = "http://unicorn-garage:3900"
    GARAGE_ACCESS_KEY: str = ""
    GARAGE_SECRET_KEY: str = ""
    GARAGE_BUCKET: str = "tax-planning-ops"
    # TPO-SILENT-7: dev opt-out. When Garage has no credentials (and the PDF
    # service has no URL), put_object/render fail loud with a typed error
    # instead of pretending to store. Set true in dev to keep the old
    # no-op behaviour (one WARNING per process); default false so a
    # misconfigured ring cannot silently drop uploaded returns.
    TPO_ALLOW_NO_STORAGE: bool = False
    OCR_QWENVL_URL: str = ""
    OCR_QWENVL_ENABLED: bool = False
    PDF_SERVICE_URL: str = ""
    # Accounting-Ops federation read (AO P&L → business-entity net income).
    # AO is live on centerdeep exposing GET /api/workspaces/{ws}/reports/pl.
    # Auth = the suite-canonical brokered token: TPO mints its KC service token,
    # exchanges it at Brigade (RFC-8693) for an AO-audience token, and sends that
    # — AO trusts Brigade, not TPO's Keycloak. Disabled until both ends are wired;
    # when off, the sync endpoint returns 503 cleanly.
    ACCOUNTING_OPS_URL: str = ""
    ACCOUNTING_OPS_ENABLED: bool = False
    # Audience the AO-bound (Brigade-issued) token must carry — AO expects
    # `accounting-ops`. Used as the requested audience in the Brigade exchange.
    ACCOUNTING_OPS_AUDIENCE: str = ""
    # Static bearer override for testing / bypassing the mint+exchange.
    ACCOUNTING_OPS_SERVICE_TOKEN: str = ""
    ACCOUNTING_OPS_TIMEOUT_SECONDS: float = 10.0
    # Brigade RFC-8693 token-exchange endpoint. Empty → send the raw KC token
    # (legacy/testing); set it to use the canonical broker the suite trusts.
    BRIGADE_TOKEN_URL: str = ""
    # Exchange client auth; default to TPO's KC client when unset.
    BRIGADE_CLIENT_ID: str = ""
    BRIGADE_CLIENT_SECRET: str = ""

    # LLM gateway (LiteLLM, OpenAI-compatible). Drives OCR field-structuring +
    # the planning agents. On the dev box: http://unicorn-litellm:4000/v1.
    LLM_GATEWAY_URL: str = ""
    LLM_API_KEY: str = ""
    LLM_TEXT_MODEL: str = "qwen3.6-35b-a3b"  # agents/reasoning (thinking ON)
    # 1040 structuring: qwen3.6 with thinking OFF — faster than gemma4 (~0.8 vs
    # 1.4s, equally exact) and same model family as the agents → fewer router swaps.
    LLM_OCR_MODEL: str = "qwen3.6-35b-a3b"
    LLM_TIMEOUT_SECONDS: float = 90.0

    # Vision tier (scanned/image 1040s): a VLM served WITH a vision projector.
    # Now registered in the suite gateway as model `qwen3.6-vision` →
    # Qwen3.6-35B-A3B-Vision (mmproj) on midboy1's RTX 6000 (llama-swap :8088),
    # rate-limited + tier=paid so it isn't spun up casually by every caller.
    # Leave LLM_VISION_GATEWAY_URL empty → goes through unicorn-litellm:4000 and
    # is metered via Lago like the rest. Set it only to bypass the gateway and
    # hit the box directly (e.g. http://100.121.80.175:8088/v1). Empty model
    # disables the VLM tier. The P40 variant (-p40) and the 3090 are NOT wired.
    LLM_VISION_GATEWAY_URL: str = ""  # falls back to LLM_GATEWAY_URL when empty
    LLM_VISION_MODEL: str = "qwen3.6-vision"
    OCR_RENDER_DPI: int = 200
    OCR_MAX_PAGES: int = 10
    OCR_TIMEOUT_SECONDS: float = 120.0

    # Alt image tier: a traditional OCR microservice (PaddleOCR/docTR on the
    # GTX 1070). POSTs page images, returns text → fed to LLM_OCR_MODEL.
    OCR_SERVICE_URL: str = ""

    @field_validator("KEYCLOAK_JWKS_URL", mode="before")
    @classmethod
    def derive_jwks_url(cls, value: str, info) -> str:  # type: ignore[no-untyped-def]
        if value:
            return value
        issuer = info.data.get("KEYCLOAK_ISSUER", "")
        if issuer:
            return f"{issuer.rstrip('/')}/protocol/openid-connect/certs"
        return ""

    @field_validator("KEYCLOAK_AUDIENCE", mode="before")
    @classmethod
    def default_audience(cls, value: str | None, info) -> str:  # type: ignore[no-untyped-def]
        return value or info.data.get("KEYCLOAK_CLIENT_ID", "tax-planning-ops")

    @field_validator("KEYCLOAK_EXPECTED_AUDIENCES", "MCP_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def split_csv_list(cls, value: object) -> object:
        """Accept a JSON list or a comma-separated env string."""
        if value is None or value == "":
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("expected a JSON list")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    @field_validator("MCP_ALLOWED_ORIGINS")
    @classmethod
    def normalise_mcp_origins(cls, value: list[str]) -> list[str]:
        return [item.strip().rstrip("/") for item in value if item.strip()]

    @field_validator("PUBLIC_BASE_URL", mode="before")
    @classmethod
    def strip_public_base(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip().rstrip("/")

    @model_validator(mode="after")
    def fail_closed_standalone(self) -> Settings:
        if self.STANDALONE_MODE and self.ENV == "prod":
            raise ValueError("STANDALONE_MODE=true is not allowed in prod")
        return self

    @model_validator(mode="after")
    def fail_closed_brigade_client_id(self) -> Settings:
        # BRIGADE_CLIENT_ID joins the service-principal azp denylist that
        # caller_is_user_principal (TPO-MACH-1) checks before self-serve.
        # Users log in through KEYCLOAK_CLIENT_ID, so setting the exchange
        # client to that same id would classify every real human token as a
        # service principal and 403 every self-serve login. The exchange
        # already defaults to TPO's KC client when BRIGADE_CLIENT_ID is
        # unset, so refusing here costs nothing and catches the misconfig
        # at startup instead of at the login wall.
        if self.BRIGADE_CLIENT_ID and self.BRIGADE_CLIENT_ID == self.KEYCLOAK_CLIENT_ID:
            raise ValueError(
                "BRIGADE_CLIENT_ID must not equal KEYCLOAK_CLIENT_ID: the login "
                "client's azp would be treated as a service principal and every "
                "human self-serve login would be refused (TPO-MACH-1)"
            )
        return self

    @model_validator(mode="after")
    def fail_closed_cors_origins(self) -> Settings:
        # TPO-CONFIG-F6: an origin without a host (a bare scheme such as
        # "https://") matches every request of that scheme: a deploy that
        # leaves DOMAIN empty interpolates CORS_ORIGINS to ["https://"],
        # which would open the CORS allow-list (and the door's gui
        # detection) to any https site. Refuse to boot instead of serving
        # a wildcard.
        for origin in self.CORS_ORIGINS:
            if not urlparse(origin.strip()).netloc:
                raise ValueError(
                    f"CORS_ORIGINS entry {origin!r} has no host: an empty "
                    "DOMAIN interpolates the deploy origin to a bare "
                    "scheme, which matches every request of that scheme. "
                    "Set DOMAIN (TPO-CONFIG-F6)"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
