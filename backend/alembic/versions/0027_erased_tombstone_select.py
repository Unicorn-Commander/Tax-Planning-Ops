"""TPO-ERASE-1 fix (E1): let the app role see its OWN erased tombstone row.

An erased membership KEEPS its row as the anti-resurrection fence, with
``user_uc_uid`` replaced by ``erased:<sha256(subject)>`` (app.services.
erasure.erased_token). The 0024 app-role SELECT policy shows only
``user_uc_uid = current_uc_uid()``, so the raw person can no longer see the
tombstone written from their own subject and the removal fence
(``app.services.workspaces.removed_workspace_ids``, the invitation-accept
refusal in ``app.services.members``) would read an erased person as "no row
at all" - not removed - and a pre-erasure invitation could walk them back in.

This replaces ``workspace_membership_select`` with the same policy plus one
arm: the row whose ``user_uc_uid`` is the sha256 pseudonym OF THE BINDING
SUBJECT (``sha256`` is core PostgreSQL since 11; ``convert_to`` pins UTF-8,
matching ``hashlib.sha256(subject.encode())`` in Python). A caller still sees
no one else's rows: the pseudonym is computed from ``current_uc_uid()``
itself, and a raw subject cannot be derived from it. Downgrade restores the
0024 policy text verbatim. Purely additive: no data, no table, no grant
change.

Revision ID: 0027_erased_tombstone_select
Revises: 0027_strategist_memo_cache
Create Date: 2026-12-13
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0027_erased_tombstone_select"
down_revision: str | None = "0027_strategist_memo_cache"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUNTIME_ROLE = "tax_planning_ops_app"

_POLICY_0024 = """
CREATE POLICY workspace_membership_select ON workspace_membership
FOR SELECT TO {role}
USING (
    user_uc_uid = current_uc_uid()
    OR (
        current_setting('app.membership_read', true) = '1'
        AND workspace_membership_is_member(workspace_id)
    )
)
"""

_POLICY_0027 = """
CREATE POLICY workspace_membership_select ON workspace_membership
FOR SELECT TO {role}
USING (
    user_uc_uid = current_uc_uid()
    OR user_uc_uid = (
        'erased:' || encode(sha256(convert_to(current_uc_uid(), 'UTF8')), 'hex')
    )
    OR (
        current_setting('app.membership_read', true) = '1'
        AND workspace_membership_is_member(workspace_id)
    )
)
"""


def upgrade() -> None:
    op.execute("DROP POLICY IF EXISTS workspace_membership_select ON workspace_membership")
    op.execute(_POLICY_0027.format(role=RUNTIME_ROLE))


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS workspace_membership_select ON workspace_membership")
    op.execute(_POLICY_0024.format(role=RUNTIME_ROLE))
