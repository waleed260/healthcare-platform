from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# System roles a clinic owner may hand out through an invitation. Owner and manager
# (audit/staff visibility) stay out; elevated access must be granted deliberately
# from the staff drawer after acceptance.
InvitableRole = Literal["receptionist", "doctor", "website_editor"]
INVITABLE_ROLES: tuple[str, ...] = ("receptionist", "doctor", "website_editor")


class StaffInvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    role_name: InvitableRole = "receptionist"


class StaffStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    status: str = Field(pattern="^(active|suspended|deactivated)$")


class StaffArchiveCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)


class ManualResetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class RoleAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role_id: UUID


class RoleSetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role_ids: list[UUID] = Field(default_factory=list, max_length=50)


class RoleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    permissions: list[str] = Field(default_factory=list, max_length=200)


class RoleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    permissions: list[str] | None = Field(default=None, max_length=200)


class BranchScopeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch_id: UUID
