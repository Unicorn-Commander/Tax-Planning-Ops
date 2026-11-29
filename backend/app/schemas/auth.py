from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

# 403 body for a caller whose app-side membership was removed (TPO-REMOVE-1):
# the soft-delete tombstone (workspace_membership.deleted_at) beats the token's
# workspace claim. Deliberately NOT the "not included in your plan" body: the
# caller IS entitled, they were removed from the workspace in the app. No
# onboarding link: re-joining goes through the workspace's owner (a new
# invitation or a member re-add), not through plan onboarding.
MEMBERSHIP_INACTIVE_DETAIL = (
    "membership_inactive: your membership in this workspace was removed; "
    "ask the workspace owner for an invitation"
)


class WorkspaceMembership(BaseModel):
    workspace_id: UUID = Field(alias="workspaceId")
    slug: str | None = None
    display_name: str | None = Field(default=None, alias="displayName")
    role: str = "advisor"
    is_default: bool = Field(default=False, alias="isDefault")


class AuthContext(BaseModel):
    claims: dict[str, Any]
    uc_uid: str
    workspace_id: UUID
    authorized_workspace_ids: set[UUID]
    scopes: set[str]
    # The Ops-Center org that entitled this request (None with the door off).
    org_id: UUID | None = None
    # TPO-REMOVE-1: the caller was removed from workspace_id. Only the route
    # that accepts an invitation ever sees such a context; get_auth_context and
    # require_scopes refuse it everywhere else.
    membership_removed: bool = False


class MeResponse(BaseModel):
    sub: str
    workspace_id: UUID
    authorized_workspace_ids: list[UUID]
    # The caller's named workspaces (for the switcher). Empty for legacy tokens
    # until a membership is recorded; the active workspace is always included.
    workspaces: list[WorkspaceMembership] = Field(default_factory=list)
    scopes: list[str]
    claims: dict[str, Any]
