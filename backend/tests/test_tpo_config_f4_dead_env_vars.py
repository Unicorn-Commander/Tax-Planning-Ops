"""TPO-CONFIG-F4: the deploy config carries no dead env vars.

Each var asserted below was documented or passed to a container but never
read: the app reads OCR_QWENVL_ENABLED (not the URL), the backend never
opens Redis (REDIS_URL was passed to a process that never read it), the
Postgres image gets its password from OWNER_DB_PASSWORD, and the frontend
signs in through the backend's Keycloak flow (it reads no
NEXT_PUBLIC_KEYCLOAK_* build input, so the trio and its two source vars
KEYCLOAK_URL / KEYCLOAK_REALM are orphans). Restoring any removed line
turns the matching assertion red.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


def test_env_example_documents_no_dead_vars() -> None:
    example = (DEPLOY / ".env.example").read_text()
    for var in (
        "BRIGADE_URL",
        "BRIGADE_SERVICE_TOKEN",
        "OCR_QWENVL_URL",
        "POSTGRES_PASSWORD",
        "KEYCLOAK_URL",
        "KEYCLOAK_REALM",
    ):
        assert not re.search(rf"^{var}=", example, re.M), (
            f"{var} has no reader; it must not be documented as a deploy input"
        )
    # The live neighbours the removal must not have touched.
    assert re.search(r"^BRIGADE_TOKEN_URL=", example, re.M)
    assert re.search(r"^RUNTIME_DB_PASSWORD=", example, re.M)
    assert re.search(r"^OWNER_DB_PASSWORD=", example, re.M)
    assert re.search(r"^REDIS_PASSWORD=", example, re.M)
    assert re.search(r"^OCR_SERVICE_URL=", example, re.M)
    assert re.search(r"^KEYCLOAK_CLIENT_ID=", example, re.M)


def test_compose_passes_no_dead_vars() -> None:
    compose = (DEPLOY / "docker-compose.yml").read_text()
    assert not re.search(r"^\s+REDIS_URL:", compose, re.M), (
        "the backend never reads REDIS_URL; do not pass it to the container"
    )
    assert "NEXT_PUBLIC_KEYCLOAK_" not in compose, (
        "the frontend build reads no NEXT_PUBLIC_KEYCLOAK_* input"
    )
    # The image's POSTGRES_PASSWORD comes from OWNER_DB_PASSWORD; nothing
    # may interpolate a separate POSTGRES_PASSWORD from the .env.
    assert "${POSTGRES_PASSWORD}" not in compose


def test_frontend_dockerfile_takes_no_keycloak_build_args() -> None:
    dockerfile = (ROOT / "frontend" / "Dockerfile").read_text()
    assert "NEXT_PUBLIC_KEYCLOAK_" not in dockerfile
    # The live build arg the removal must not have touched.
    assert re.search(r"^ARG NEXT_PUBLIC_API_URL$", dockerfile, re.M)


def test_deploy_doc_lists_no_orphaned_keycloak_vars() -> None:
    doc = (ROOT / "docs" / "DEPLOY.md").read_text()
    assert not re.search(r"^KEYCLOAK_URL=", doc, re.M)
    assert not re.search(r"^KEYCLOAK_REALM=", doc, re.M)
    assert re.search(r"^KEYCLOAK_CLIENT_ID=", doc, re.M)
