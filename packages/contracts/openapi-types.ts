// GENERATED FILE. Do not edit; run: python3 packages/contracts/generate_types.py

export type AdmissionCreateAdmissionTypeValue = "elective" | "emergency" | "transfer" | "observation";
export type AnnouncementCreateSeverityValue = "info" | "warning" | "critical";
export type AnnouncementUpdateSeverityValue = "info" | "warning" | "critical";
export type AppointmentDecisionRequestScopeValue = "single" | "series";
export type AppointmentRescheduleRequestScopeValue = "single" | "series";
export type AppointmentTransitionRequestScopeValue = "single" | "series";
export type AppointmentTransitionRequestToStatusValue = "confirmed" | "cancelled" | "arrived" | "waiting" | "in_consultation" | "completed" | "no_show";
export type CatalogStatusUpdateStatusValue = "active" | "inactive" | "archived";
export type ClinicLifecycleUpdateActionValue = "approve" | "suspend" | "reactivate" | "archive" | "restore";
export type ClinicStatusUpdateStatusValue = "active" | "suspended" | "archived";
export type ConsentCreateStatusValue = "granted" | "withdrawn" | "declined";
export type DischargeCreateDischargeTypeValue = "regular" | "against_advice" | "referral" | "transfer";
export type ExportJobCreateExportTypeValue = "patient_access" | "audit";
export type FollowUpCreatePriorityValue = "low" | "normal" | "high";
export type FormTemplateStatusStatusValue = "active" | "archived";
export type PatientNoteCreateVisibilityValue = "clinic" | "care_team" | "private_doctor";
export type PrescriptionStatusUpdateStatusValue = "active" | "completed" | "discontinued";
export type PrivacyRequestCreateRequestTypeValue = "access" | "correction" | "deletion" | "restriction";
export type PrivacyRequestResolveExpectedStatusValue = "requested" | "in_review" | "approved" | "rejected" | "completed";
export type PrivacyRequestResolveStatusValue = "in_review" | "approved" | "rejected" | "completed";
export type StaffStatusUpdateStatusValue = "active" | "suspended" | "deactivated";
export type SubscriptionUpdateStatusValue = "trialing" | "active" | "past_due" | "cancelled";
export type VitalCreateVitalTypeValue = "blood_pressure" | "condition" | "procedure" | "allergy" | "temperature" | "heart_rate" | "weight" | "height" | "note";
