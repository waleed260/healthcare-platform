from pydantic import BaseModel, ConfigDict, Field

from app.modules.staff.schemas import InvitableRole


class AccessRequestCreate(BaseModel):
    """Public self-service access request. The requester supplies only a hint of
    the role/reason; the administrator decides the actual role on approval."""

    model_config = ConfigDict(extra="forbid")

    clinic_slug: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=320)
    display_name: str | None = Field(default=None, max_length=200)
    requested_role: str | None = Field(default=None, max_length=100)
    reason: str | None = Field(default=None, max_length=1000)


class AccessRequestApprove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    # Same allowlist as a direct staff invitation: owner/manager/platform roles are
    # never granted through an access-request approval, only from the staff drawer.
    role_name: InvitableRole


class AccessRequestReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=1000)
