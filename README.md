# Tax-Planning-Ops

A self-hosted tax planning desk for a small company (an advisor or CPA firm) and its AI agents: keep a book of clients, project the household and its businesses, price strategies, and schedule the quarterlies.

> Planning estimates only. Not a filed return and not tax advice. Figures are projections from advisor-entered assumptions and editable bracket tables.

Part of [Unicorn Commander](https://unicorncommander.ai). Licensed under Apache-2.0 (see [LICENSE](LICENSE)).

![The client book](docs/screenshots/clients.webp)

## What it does today

- **A client book with plans.** Create clients, upload a filed Form 1040 PDF, confirm it into a locked base snapshot, and open a target-year plan with recomputed snapshots, implementation tasks, and realized outcomes (`backend/app/services/clients.py`, `backend/app/services/lifecycle.py`, `backend/app/services/plans.py`, `backend/app/services/tasks.py`, `backend/app/services/realized.py`).
- **Federal and state planning engines.** 21 engine modules compute Form 1040 tax (ordinary, preferential gains, NIIT, additional Medicare), a comprehensive pass-through household (K-1s, S corp, rentals, AMT, QBI, self-employment tax), a C corporation view, quarterly safe-harbor estimates, charitable bunching, multi-year projections, and Roth conversion and S corporation compensation searches (`backend/app/engines/`, tested in `backend/tests/`). State tax configs cover 51 jurisdictions (all 50 states and DC), several with simplified rules (`backend/app/state_configs.py`, `backend/app/state_brackets.py`; `backend/tests/test_state_configs.py` asserts the 51).
- **A strategy library with an explicit ROI method.** Each catalog row prices savings as `amount x effective rate`, `amount x custom rate`, or a manual figure; adding a strategy to a plan is a separate, scoped action (`backend/app/engines/strategy_roi.py`, `backend/app/services/strategies.py`).
- **An AI strategist you can watch.** A console run streams plan steps, engine calls, findings, and a draft memo over server-sent events; every figure comes from the engines, and signing a memo seals a content hash onto the audit journal (`backend/app/api/stream.py`, `backend/app/services/memo.py`). Without an LLM gateway configured, structured findings still return and the narrative is omitted.
- **MCP for agents, two ways.** A stdio MCP server exposes 31 tools that proxy the REST API (`mcp/server.py`, `mcp/tools.json`), and the API itself serves the same tool registry as JSON-RPC 2.0 at `POST /api/v1/mcp`, authenticated with durable `tpo_pat_` personal access tokens minted at `/api/v1/auth/pats` (`backend/app/api/mcp.py`, `backend/app/security/pat.py`). The server computes no tax; the API re-applies auth, scopes and row-level security on every call.
- **A hash-chained audit journal.** Audited actions append SHA-256 chain events per workspace; the runtime database role has `SELECT` and `INSERT` only, and `GET /api/v1/lifecycle/audit/verify` recomputes the chain (`backend/app/services/audit.py`, `backend/app/api/lifecycle.py`, `backend/tests/test_audit_chain.py`).
- **Documents, honestly configured.** Plan documents render through an optional PDF service and store bytes only when S3-compatible (Garage) credentials are set; unset paths still create versioned records and say so (`backend/app/services/pdf.py`, `backend/app/integrations/garage.py`, `backend/app/integrations/pdf_service.py`).
- **A demo firm to poke at.** An opt-in "Sample Firm (demo)" workspace seeds example clients, strategies, snapshots and quarterlies produced by the real engines (`backend/app/services/demo_seed.py`).

What is early: the Form 2210 underpayment engine exists with tests but the season board does not call it yet (`backend/app/engines/form2210.py`); the `upload_return_document` MCP tool cannot send the required multipart file through the JSON-only proxy, so uploads go through the UI or REST API (`backend/tests/test_mcp_upload_tool_message.py`); state rules are simplified; and the docs under `docs/` include design-phase roadmaps that are not shipped features.

## Part of Unicorn Commander

Tax-Planning-Ops is one app of an open-source suite called Unicorn Commander. The suite shares one Keycloak sign-in (realm `uchub`, scopes `taxplan:advisor` and `taxplan:admin`), and Tax-Planning-Ops works with AI agents through MCP. An optional entitlement check asks Ops-Center whether the caller's organisation has `tax_ops_access` before granting workspace access (`backend/app/integrations/control_plane.py`, `ENTITLEMENT_CHECK_ENABLED` in `backend/app/core/config.py`). An optional read pulls profit and loss from [Accounting-Ops](https://github.com/Unicorn-Commander/Accounting-Ops) for a linked business entity (`backend/app/integrations/accounting_ops.py`, off by default).

## Run it yourself

Python 3.12, Node.js 22 and Postgres 17 match the Dockerfiles, the compose file and CI (`CONTRIBUTING.md`, `deploy/docker-compose.yml`, `.github/workflows/ci.yml`).

### Laptop, no Keycloak

```bash
docker run -d --name tax-planning-ops-postgres \
  -e POSTGRES_USER=tax_planning_ops_owner \
  -e POSTGRES_PASSWORD='<owner-password>' \
  -e POSTGRES_DB=tax_planning_ops \
  -p 55432:5432 postgres:17-alpine

cd backend
python3 -m venv .venv
./.venv/bin/pip install -r requirements-dev.txt

# Owner URL for migrations, app-role URL for runtime (names: MIGRATION_DATABASE_URL,
# DATABASE_URL, RUNTIME_DB_PASSWORD; defaults in backend/app/core/config.py).
export MIGRATION_DATABASE_URL='postgresql+asyncpg://tax_planning_ops_owner:<owner-password>@localhost:55432/tax_planning_ops'
export RUNTIME_DB_PASSWORD='<runtime-password>'
export DATABASE_URL='postgresql+asyncpg://tax_planning_ops_app:<runtime-password>@localhost:55432/tax_planning_ops'

./.venv/bin/python -m app.db.bootstrap   # creates the NOBYPASSRLS app role, runs Alembic
ENV=dev STANDALONE_MODE=true ENTITLEMENT_CHECK_ENABLED=false \
  ./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Standalone mode accepts any bearer token for local use and refuses to start when `ENV=prod` (`backend/app/core/config.py`). The entitlement check is on by default (`ENTITLEMENT_CHECK_ENABLED` in `backend/app/core/config.py`) and answers 403 with no Ops-Center configured (`backend/app/core/auth.py`, `backend/app/integrations/control_plane.py`), so the run line turns it off since there is no Ops-Center locally. Then the UI:

```bash
cd frontend
npm ci
NEXT_PUBLIC_DEV_AUTOLOGIN=1 npm run dev   # http://localhost:3000
```

Open Settings, load the sample data, and switch to the Sample Firm (demo) workspace.

### Suite deploy

`deploy/docker-compose.yml` builds the API and the Next.js app and starts Postgres 17 and Redis 7. It is written for a host that already runs Traefik and a Keycloak realm: it joins external networks `web` and `unicorn-network`, publishes no host ports, and routes `DOMAIN` and `API_DOMAIN` through Traefik.

```bash
cd deploy
cp .env.example .env   # set the variable names it lists; never commit real values
docker compose --env-file .env up -d --build
```

You need the two external networks, a Keycloak client matching `KEYCLOAK_CLIENT_ID` and `KEYCLOAK_ISSUER` with the advisor/admin scopes on tokens, and `ENVIRONMENT=production` in `.env`. `deploy/.env.example` lists every variable name. `docs/DEPLOY.md` and `docs/DEPLOY-KEYCLOAK.md` add setup notes (they date from the design phase, so trust the compose file and code).

## Multi-user and multi-tenant

One Postgres database serves every tenant. Tenant tables have row-level security enabled and forced, and the runtime role `tax_planning_ops_app` runs `NOBYPASSRLS` with `app.current_workspace` set per transaction; migrations run as a separate owner role (`backend/alembic/versions/`, `backend/app/db/session.py`, `backend/app/db/bootstrap.py`, `backend/tests/test_rls_integration.py`).

Work is grouped into workspaces; users join a workspace through membership rows that carry a role, owners can add known suite subjects or issue single-use invitations that expire after seven days and are stored only as SHA-256 hashes (`backend/app/models/workspace.py`, `backend/app/models/membership.py`, `backend/app/services/members.py`, `backend/app/services/member_tokens.py`). Workspaces carry an `org_id` so entitlement and scoping are server-side, never taken from the request (`backend/app/models/workspace.py`, `backend/alembic/versions/0023_workspace_org_binding.py`). Scopes are `taxplan:advisor` for client work and `taxplan:admin` for the library, bracket sets and branding; admin includes advisor (`backend/app/core/auth.py`).

## Hosted version

Hosted by Magic Unicorn at [https://unicorncommander.ai](https://unicorncommander.ai).

## Contributing and security

Read [CONTRIBUTING.md](CONTRIBUTING.md) first: engine math lands in `backend/app/engines/` as a pure function with a test, and CI runs `ruff`, `mypy`, `pytest` (98 backend test modules, plus an integration-marked RLS suite against a real Postgres), the MCP server tests, and the frontend `lint` and `build`.

Report security issues privately as described in [SECURITY.md](SECURITY.md). Please do not include a real tax return in a report.

## Licence

Tax-Planning-Ops is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for the copyright line; "Magic Unicorn", "Unicorn Commander" and the app names and logos are trademarks (see [TRADEMARKS.md](TRADEMARKS.md)). The optional PDF page rendering used for OCR imports pymupdf (fitz) when it is installed; pymupdf is licensed AGPL-3.0 and is not a declared dependency.
