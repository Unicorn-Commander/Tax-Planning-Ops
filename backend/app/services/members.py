"""Workspace member management and single-use workspace invitations.

Since migration 0024 the app role holds SELECT-only on
``workspace_membership``: every write path here runs through the
SECURITY DEFINER functions created by that migration (actor checked against
``current_uc_uid()`` in the database, owner checks in the function).  The
service layer keeps the same public API and error types: ``PermissionError``
from the database's 42501, ``InvalidInvitationError``/``LastOwnerError`` from
its P0001.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError as SADBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.db.session import bind_session_context
from app.models.membership import WorkspaceMembership
from app.services.audit import append_audit_event
from app.services.member_tokens import generate_invitation_token
from app.services.workspaces import membership_states

# Fixed in the workspace_invitation_create definer (0024).
INVITATION_TTL_DAYS = 7
MEMBER_ROLE = "member"


class InvalidInvitationError(ValueError):
    """The supplied invitation is unknown, expired, consumed, or misplaced."""


class LastOwnerError(ValueError):
    """Removing the requested membership would orphan the workspace."""


def _db_error(exc: SADBAPIError) -> Exception:
    """Translate the definer functions' RAISE codes into the service's errors."""
    pgerr = getattr(exc, "orig", None)
    if pgerr is not None:
        sqlstate = getattr(pgerr, "sqlstate", None)
        if callable(sqlstate):
            sqlstate = sqlstate()
        if sqlstate == "42501":
            return PermissionError(str(pgerr))
        message = str(pgerr)
        if "last owner" in message:
            return LastOwnerError(message)
        if "member not found" in message:
            return LookupError(message)
        if "invalid or expired" in message:
            return InvalidInvitationError(message)
        return PermissionError(message)
    return exc


async def _enable_roster_read(db: AsyncSession) -> None:
    """Allow the RLS roster read for this transaction only (legacy flag; the
    0024 select policy is user-scoped and the roster read goes through the
    same flag-gated policy restored for read paths)."""
    await db.execute(text("SELECT set_config('app.membership_read', '1', true)"))


async def _active_membership(
    db: AsyncSession, *, workspace_id: UUID, uc_uid: str
) -> WorkspaceMembership | None:
    return await db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.user_uc_uid == uc_uid,
            WorkspaceMembership.deleted_at.is_(None),
        )
    )


async def _require_member(
    db: AsyncSession, *, workspace_id: UUID, uc_uid: str
) -> WorkspaceMembership:
    membership = await _active_membership(db, workspace_id=workspace_id, uc_uid=uc_uid)
    if membership is None:
        raise PermissionError("not a member of this workspace")
    return membership


async def _require_owner(
    db: AsyncSession, *, workspace_id: UUID, uc_uid: str
) -> WorkspaceMembership:
    membership = await _require_member(db, workspace_id=workspace_id, uc_uid=uc_uid)
    if membership.role != "owner":
        raise PermissionError("workspace owner required")
    return membership


async def list_members(
    db: AsyncSession, *, workspace_id: UUID, uc_uid: str
) -> list[WorkspaceMembership]:
    """List the active roster for a workspace any active member can access."""
    await _require_member(db, workspace_id=workspace_id, uc_uid=uc_uid)
    await _enable_roster_read(db)
    rows = await db.scalars(
        select(WorkspaceMembership)
        .where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.deleted_at.is_(None),
        )
        .order_by(WorkspaceMembership.created_at.asc(), WorkspaceMembership.id.asc())
    )
    return list(rows.all())


async def add_member(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    member_uc_uid: str,
) -> WorkspaceMembership:
    """Add a known subject as a normal member, idempotently.

    The actor must be an active OWNER (checked in the service for a clear
    error and re-checked in the definer function against current_uc_uid())."""
    await _require_owner(db, workspace_id=workspace_id, uc_uid=actor_uc_uid)
    await _enable_roster_read(db)
    workspace_name = await db.scalar(
        select(WorkspaceMembership.workspace_name)
        .where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.deleted_at.is_(None),
        )
        .limit(1)
    )
    if workspace_name is None:
        raise LookupError("workspace not found")

    try:
        await db.execute(
            text(
                "SELECT workspace_membership_add_member(:ws, :member, :name)"
            ),
            {
                "ws": workspace_id,
                "member": member_uc_uid,
                "name": workspace_name,
            },
        )
    except SADBAPIError as exc:
        raise _db_error(exc) from exc
    db.expire_all()
    membership = await _active_membership(
        db, workspace_id=workspace_id, uc_uid=member_uc_uid
    )
    if membership is None:
        raise LookupError("member not found in this workspace")
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="workspace.member.added",
        aggregate_type="workspace_membership",
        aggregate_id=membership.id,
        payload={"member_uc_uid": member_uc_uid, "role": membership.role},
    )
    return membership


async def create_invitation(
    db: AsyncSession, *, workspace_id: UUID, actor_uc_uid: str, invitee_uc_uid: str
) -> dict[str, Any]:
    """Create an invitation and return the raw token exactly once.

    Owner-gated in the service for a clear error and again in the definer
    ``workspace_invitation_create`` (actor = current_uc_uid(), active owner).
    The definer hashes the token, fixes role and expiry, and binds the
    invitation to ``invitee_uc_uid``: only that subject can accept it. The app
    role has no direct access to ``workspace_invitation``."""
    await _require_owner(db, workspace_id=workspace_id, uc_uid=actor_uc_uid)
    raw_token = generate_invitation_token()
    try:
        row = (
            await db.execute(
                text(
                    "SELECT o_id, o_expires_at "
                    "FROM workspace_invitation_create(:ws, :token, :invitee)"
                ),
                {"ws": workspace_id, "token": raw_token, "invitee": invitee_uc_uid},
            )
        ).one()
    except SADBAPIError as exc:
        raise _db_error(exc) from exc
    invitation_id, expires_at = row.o_id, row.o_expires_at
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="workspace.invitation.created",
        aggregate_type="workspace_invitation",
        aggregate_id=invitation_id,
        payload={
            "expires_at": expires_at.isoformat(),
            "role": MEMBER_ROLE,
            "invitee_uc_uid": invitee_uc_uid,
        },
    )
    return {"invitation_token": raw_token, "expires_at": expires_at}


async def _refuse_if_invited_before_removal(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    subject_keys: Sequence[str],
    invitation_id: UUID,
) -> None:
    """TPO-REMOVE-1: an invitation issued BEFORE the person was removed must not
    undo the removal (a member could otherwise keep one unused and walk back
    in). Called after the accept definer, inside its savepoint.

    The removal is read on a SECOND connection: this transaction already sees
    its own restored row, the other one sees what is committed, including a
    removal that committed while the definer waited for the row lock. That lock
    is held now, so no later removal of this row can slip in before our commit.
    Any of the person's keys counts; an already active row of the actor's own
    is not revived by anything, so it needs no check.

    Both instants are database times: deleted_at, and the invitation's creation
    taken from the definer's expiry (created + the fixed TTL) in its journal
    event. The app role cannot read workspace_invitation, and the journal is
    append-only and written with the invitation. No event: refused.

    A TPO-ERASE-1 erasure counts as a removal here: membership_states matches
    each key's erased pseudonym too, so an invitation predating the erasure
    cannot walk an erased person back into the workspace (the definer's fresh
    row rolls back with this refusal)."""
    engine = AsyncEngine(db.get_bind().engine)
    async with AsyncSession(engine) as committed:
        states = await membership_states(committed, subject_keys, (workspace_id,))
    rows = states.get(workspace_id, {})
    if actor_uc_uid in rows and rows[actor_uc_uid] is None:
        return
    removed_at = max((at for at in rows.values() if at is not None), default=None)
    if removed_at is None:
        return
    invited_at = await db.scalar(
        text(
            "SELECT CAST(payload->>'expires_at' AS timestamptz) - make_interval(days => :ttl) "
            "FROM audit_journal WHERE workspace_id = :ws AND aggregate_id = :invitation "
            "AND event_type = 'workspace.invitation.created'"
        ),
        {"ttl": INVITATION_TTL_DAYS, "ws": workspace_id, "invitation": invitation_id},
    )
    if invited_at is None or invited_at <= removed_at:
        raise InvalidInvitationError(
            "invitation was issued before your removal; ask the workspace owner for a new one"
        )


async def accept_invitation(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    raw_token: str,
    subject_keys: Sequence[str] | None = None,
) -> WorkspaceMembership:
    """Atomically consume an invitation and add the accepting subject.

    The definer hashes the raw token itself, checks expiry/consumption, the
    target workspace and that current_uc_uid() is the invitation's bound
    invitee, then adds that subject. The audit row is stamped for the invitation's workspace,
    re-binding the GUC so the row lands there even when the request's active
    workspace differs. ``subject_keys`` are all the keys the actor's rows can be
    stored under (default: the actor's own)."""
    await bind_session_context(db, str(workspace_id), actor_uc_uid)
    async with db.begin_nested():
        try:
            invitation_id = await db.scalar(
                text("SELECT workspace_membership_accept_invitation(:ws, :token)"),
                {"ws": workspace_id, "token": raw_token},
            )
        except SADBAPIError as exc:
            raise _db_error(exc) from exc
        await _refuse_if_invited_before_removal(
            db,
            workspace_id=workspace_id,
            actor_uc_uid=actor_uc_uid,
            subject_keys=(actor_uc_uid,) if subject_keys is None else subject_keys,
            invitation_id=invitation_id,
        )
    db.expire_all()
    member = await _active_membership(
        db, workspace_id=workspace_id, uc_uid=actor_uc_uid
    )
    if member is None:
        raise InvalidInvitationError("invitation is invalid or expired")
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="workspace.invitation.accepted",
        aggregate_type="workspace_membership",
        aggregate_id=member.id,
        payload={"invitation_id": str(invitation_id), "role": member.role},
    )
    return member


async def remove_member(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    actor_uc_uid: str,
    member_uc_uid: str,
) -> WorkspaceMembership:
    """Remove a member, refusing to orphan the workspace.

    The last-owner guard lives in the definer: it reads the target's stored
    role and counts active owners under FOR UPDATE locks. The service lookup
    only gives a clear 404 and the audit payload."""
    await _require_owner(db, workspace_id=workspace_id, uc_uid=actor_uc_uid)
    await _enable_roster_read(db)
    target = await db.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.user_uc_uid == member_uc_uid,
            WorkspaceMembership.deleted_at.is_(None),
        )
    )
    if target is None:
        raise LookupError("member not found in this workspace")
    target_id = target.id
    target_role = target.role
    try:
        await db.execute(
            text("SELECT workspace_membership_remove_member(:ws, :member)"),
            {"ws": workspace_id, "member": member_uc_uid},
        )
    except SADBAPIError as exc:
        raise _db_error(exc) from exc
    await append_audit_event(
        db,
        workspace_id=workspace_id,
        actor_uc_uid=actor_uc_uid,
        event_type="workspace.member.removed",
        aggregate_type="workspace_membership",
        aggregate_id=target_id,
        payload={"member_uc_uid": member_uc_uid, "role": target_role},
    )
    return target
