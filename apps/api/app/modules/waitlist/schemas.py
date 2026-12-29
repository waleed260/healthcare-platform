from datetime import date, time, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class WaitlistCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patient_id: UUID | None = None
    patient_name: str | None = Field(default=None, max_length=160)
    service_id: UUID
    doctor_id: UUID | None = None
    branch_id: UUID
    preferred_date: date | None = None
    preferred_time: time | None = None
    notes: str | None = Field(default=None, max_length=1000)


class WaitlistUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str | None = Field(default=None, pattern="^(waiting|offered|accepted|expired|cancelled)$")
    offered_starts_at: datetime | None = None
    notes: str | None = Field(default=None, max_length=1000)


class WaitlistEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    clinic_id: UUID
    patient_id: UUID | None = None
    patient_name: str | None = None
    service_id: UUID
    doctor_id: UUID | None = None
    branch_id: UUID
    preferred_date: date | None = None
    preferred_time: time | None = None
    status: str
    offered_starts_at: datetime | None = None
    offered_appointment_id: UUID | None = None
    notes: str | None = None
    version: int
    created_at: datetime
    updated_at: datetime
