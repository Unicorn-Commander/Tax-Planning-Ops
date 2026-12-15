"""strategist_memo_cache — TPO-LOSTREPLY-FIX-1: a GET must not re-bill the LLM.

GET /agents/clients/tax-years/{id}/strategist runs the strategist on EVERY
request, and each call mints a fresh gateway Idempotency-Key, so a page load,
refresh, proxy retry or a client retrying a lost reply bills the LLM again for
the same computation. This table caches the LLM-authored memo per
(workspace, client_tax_year) under ``inputs_digest``: sha256 over
LLM_TEXT_MODEL + "\\n" + the full authoring prompt (client name, situation,
return block, objectives block, trajectory summary, source documents and the
engine findings; the LLM prompt inputs, not the reply). A GET recomputes the
(free, deterministic) engine state; when the digest matches a cached row the
memo is served without any gateway call; a changed digest (edited planning
profile, new source document, model swap) regenerates and stores a new row.

Additive + workspace-scoped: mirrors the 0012 strategist_run pattern (owner,
runtime grants, RLS + FORCE with the workspace_isolation policy). Kept separate
from strategist_run so a GET never mints immutable run rows (those feed the
memo redline) and because the run's payload_hash covers findings+memo while
this cache keys on the inputs alone. Rows are cache, not records: the
downgrade drops the table (memo bodies regenerate on the next GET).

Revision ID: 0027_strategist_memo_cache
Revises: 0026_oauth_state_pkce
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0027_strategist_memo_cache"
down_revision: str | None = "0026_oauth_state_pkce"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "strategist_memo_cache"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("client_tax_year_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("inputs_digest", sa.String(length=64), nullable=False),
        sa.Column("memo_text", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["client_tax_year_id"], ["client_tax_year.id"], ondelete="CASCADE"
        ),
    )
    op.create_index(f"ix_{TABLE}_workspace_id", TABLE, ["workspace_id"])
    op.create_index(
        f"ix_{TABLE}_lookup", TABLE, ["workspace_id", "client_tax_year_id", "inputs_digest"]
    )

    # Workspace isolation, mirrors 0012 strategist_run.
    op.execute(f"ALTER TABLE {TABLE} OWNER TO tax_planning_ops_owner")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {TABLE} TO tax_planning_ops_app")
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY {TABLE}_workspace_isolation ON {TABLE}
        FOR ALL TO tax_planning_ops_app
        USING (workspace_id = current_workspace_id())
        WITH CHECK (workspace_id = current_workspace_id())
        """
    )


def downgrade() -> None:
    # Cache rows are regenerable narration, not records: dropping is loss-free.
    op.drop_index(f"ix_{TABLE}_lookup", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_workspace_id", table_name=TABLE)
    op.execute(f"REVOKE ALL ON {TABLE} FROM tax_planning_ops_app")
    op.drop_table(TABLE)
