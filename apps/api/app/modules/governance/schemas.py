import json
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.authorization.permissions import validate_permission_code


class SubscriptionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_code: str = Field(min_length=1, max_length=80)
    status: str = Field(pattern="^(trialing|active|past_due|cancelled)$")


class SupportAccessCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=10, max_length=1000)
    permissions: list[str] = Field(min_length=1, max_length=20)
    expires_in_minutes: int = Field(ge=1, le=60)
    approved_by_user_id: UUID | None = None

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, values: list[str]) -> list[str]:
        return [validate_permission_code(value) for value in values]


class PrivacyRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_type: str = Field(pattern="^(access|correction|deletion|restriction)$")
    reason: str = Field(min_length=1, max_length=1000)


class PrivacyRequestResolve(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_status: str = Field(pattern="^(requested|in_review|approved|rejected|completed)$")
    status: str = Field(pattern="^(in_review|approved|rejected|completed)$")
    resolution_note: str | None = Field(default=None, max_length=2000)


class PrivacyIdentityVerify(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_note: str = Field(min_length=5, max_length=500)


class ExportJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    export_type: str = Field(pattern="^(patient_access|audit)$")
    patient_id: UUID | None = None
    privacy_request_id: UUID | None = None


class PlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=80, pattern="^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=160)
    limits: dict[str, int | None] = Field(default_factory=dict, max_length=50)


class PlanLimitUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit_value: int | None = Field(default=None, ge=0)
    enabled: bool = True


class PlanUpdate(BaseModel):
    """Rename or (de)activate a plan. The code is immutable because signup requests and
    subscriptions reference it by value."""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    active: bool = True


class ClinicLifecycleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # archive/restore are the platform "delete": archived clinics leave the tenant list and
    # cannot sign in, but their rows are retained (see PRIVACY/integrity rules — no hard delete).
    action: str = Field(pattern="^(approve|suspend|reactivate|archive|restore)$")
    reason: str = Field(min_length=10, max_length=1000)
    expected_version: int = Field(ge=1)


class PlatformClinicUpdate(BaseModel):
    """Renaming/re-locating a tenant. Named Platform* so it does not collide with
    authorization.schemas.ClinicUpdate, which edits a clinic's own profile row."""
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    timezone: str = Field(min_length=1, max_length=60)
    locale: str = Field(default="en", min_length=2, max_length=20)
    expected_version: int = Field(ge=1)


class PlatformSupportAccessCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clinic_id: UUID
    requested_by_user_id: UUID
    approved_by_user_id: UUID
    reason: str = Field(min_length=10, max_length=1000)
    permissions: list[str] = Field(min_length=1, max_length=20)
    expires_in_minutes: int = Field(ge=1, le=60)

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, values: list[str]) -> list[str]:
        return [validate_permission_code(value) for value in values]


class RetentionPolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    jurisdiction: str = Field(min_length=2, max_length=120)
    rules: dict[str, Any] = Field(default_factory=dict)

    @field_validator("rules")
    @classmethod
    def validate_rules_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, separators=(",", ":"), sort_keys=True)) > 16000:
            raise ValueError("retention rules are too large")
        return value


class RetentionPolicyAssign(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: UUID


class AnnouncementCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)
    severity: str = Field(default="info", pattern="^(info|warning|critical)$")
    ends_at: str | None = Field(default=None, max_length=40)


class AnnouncementUpdate(BaseModel):
    """Editing an announcement replaces the whole message, so every field is required."""
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)
    severity: str = Field(default="info", pattern="^(info|warning|critical)$")
    ends_at: str | None = Field(default=None, max_length=40)


class ClinicCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(min_length=2, max_length=80, pattern="^[a-z0-9][a-z0-9-]*[a-z0-9]$")
    owner_email: str = Field(min_length=5, max_length=320)
    timezone: str = Field(default="UTC", max_length=60)
    default_currency: str = Field(default="PKR", min_length=3, max_length=3, pattern="^[A-Z]{3}$")


class TenantIsolationCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clinic_a_id: UUID
    clinic_b_id: UUID
