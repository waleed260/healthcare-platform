import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Pragmatic email shape check (full RFC validation is neither needed nor desirable for a
# public form); normalize_email still owns canonicalization downstream.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")


class SignupRequestCreate(BaseModel):
    """Public clinic signup. No password, no clinic_id, no role, no is_platform_admin:
    extra='forbid' rejects any attempt to inject privileged or tenant fields."""

    model_config = ConfigDict(extra="forbid")

    clinic_name: str = Field(min_length=2, max_length=200)
    owner_name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=320)
    contact_number: str | None = Field(default=None, max_length=40)
    clinic_type: str | None = Field(default=None, max_length=80)
    requested_plan_code: str | None = Field(default=None, max_length=60)
    timezone: str = Field(default="UTC", max_length=60)

    @field_validator("email")
    @classmethod
    def _email_shape(cls, value: str) -> str:
        if not _EMAIL_RE.match(value.strip()):
            raise ValueError("enter a valid email address")
        return value


class SignupApprove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    # Admin confirms/overrides the plan at approval; omitted keeps the requested plan.
    plan_code: str | None = Field(default=None, max_length=60)
    # Optional slug override; otherwise one is derived from the clinic name.
    slug: str | None = Field(default=None, min_length=2, max_length=80)

    @field_validator("slug")
    @classmethod
    def _slug_shape(cls, value: str | None) -> str | None:
        if value is not None and not _SLUG_RE.match(value):
            raise ValueError("slug may contain only lowercase letters, numbers and hyphens")
        return value


class SignupReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1000)
