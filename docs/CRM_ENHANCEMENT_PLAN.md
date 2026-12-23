# CRM Enhancement Plan — Summary

> Date: 2026-12-23 · Status: proposed, not started

## Where the CRM is strong today

Multi-tenant RLS, roles/permissions, patients, leads, appointments (availability, leaves, blocked slots), queue, encounters, clinical forms/tools, prescriptions, medical media, packages, invoices/payments/refunds/expenses/commissions, inventory (suppliers, warehouses, purchase orders, transfers), tasks/follow-ups, in-app + web-push notifications, background jobs, saved reports + CSV, privacy/audit, files with scan, staff, signup, plans/upgrades, website builder (blog, forms, testimonials, SEO, domains), platform admin.

## Main gaps (what is missing)

1. **No outbound messaging** — email is used only for signup. There is no email/SMS/WhatsApp send path. Patients get no appointment reminder, recall, or receipt message.
2. **No online payments** — payments are entered by staff only. No payment link for booking/invoices.
3. **No patient self-service** — patients cannot view appointments, prescriptions, invoices, or documents.
4. **Scheduling is single-visit only** — no recurring appointments, waitlist, Google Calendar sync, or drag-and-drop calendar.
5. **Finance polish** — no outstanding aging report, no cash-drawer session, no low-stock/expiry alerts.
6. **Clinical carry-over** — prescription tab on the encounter page is still missing (API exists). No lab orders/results.
7. **Global UX** — no global search, no CSV import for patients/leads, no bulk actions, English only (no Urdu/RTL).
8. **Operations** — no staging/live backend yet; no error tracking or uptime monitoring; audit log has no viewer UI.

## Plan (phased, each phase is one shippable change)

### Phase 1 — Communication hub (highest impact)
- Global notification templates (per clinic, per event) + delivery log table + patient opt-out flag.
- Channel adapter interface: email first, then SMS/WhatsApp via a provider the user picks (node to confirm; a card may be needed).
- Automatic triggers on the existing `background_jobs`: appointment reminder (24h before), booking confirmation, follow-up due, payment receipt.
- Frontend: templates page, delivery log, resend action, quiet-hours setting.
- **Why first:** cuts no-shows and manual calls. Reuses jobs + notifications + queue.

### Phase 2 — Front desk and scheduling upgrades
- Recurring appointments (weekly/monthly series, edit one vs all).
- Waitlist: add patient to a service/doctor/day; auto-offer freed slots.
- Calendar view with drag-and-drop reschedule and doctor/branch filters.
- Google Calendar two-way sync (optional toggle per doctor).
- No-show tracking in reports.

### Phase 3 — Finance and inventory polish
- Outstanding aging report (0–30 / 31–60 / 60+), patient statement.
- Cash-drawer session: open/close, expected vs counted, variance per user.
- Partial payment allocation to invoices (if not already complete).
- Low-stock reorder alert + purchase-order suggestion; expiry date fields and near-expiry list.
- Patient wallet / advance deposit.

### Phase 4 — Patient portal and online payments
- Patient login (magic link or OTP) to a limited portal: appointments, prescriptions (print/PDF), invoices, documents, booking/reschedule, pay online.
- Payment link on invoices and booking deposits; webhook to mark paid; reconciliation screen.
- Needs a payment provider account and HTTPS staging API.

### Phase 5 — Clinical completion
- Re-add Prescriptions tab on the encounter detail page (backend ready).
- Encounter/detailed prescription print to PDF (A4).
- Lab orders and results (simple order → result upload → patient timeline).
- Growth chart / vitals trend on patient page.

### Phase 6 — Global UX and platform features
- Global search (patients, leads, invoices, appointments) in the top bar.
- CSV import/export for patients, leads, inventory.
- Bulk actions (tag, assign, message) on list pages.
- Urdu (RTL) and English UI; language setting per user and clinic.
- Audit log viewer in Security; 2FA enforcement per clinic.
- Platform: clinic onboarding wizard, per-clinic feature flags, subscription billing for clinics, announcements in admin.

### Phase 7 — Operations and reliability
- Host the backend on a no-card host; staging + production URLs; Vercel `API_URL`.
- Error tracking, uptime checks, nightly backup verify, alert channel for failed background jobs.
- Optional later: AI assist (visit summary, lead auto-reply, no-show prediction).

## Priority and effort

| Phase | Impact | Effort | Blocked by |
|---|---|---|---|
| 1 Communication hub | High | Medium | provider choice / credentials |
| 2 Scheduling upgrades | High | Medium | none |
| 3 Finance / inventory | Medium | Medium | none |
| 4 Patient portal + payments | High | High | backend hosting, payment provider |
| 5 Clinical completion | Medium | Low–Medium | none |
| 6 Global UX / platform | Medium | Medium–High | none |
| 7 Operations | High (safety) | Low–Medium | host login |

## Recommendation

Start with **Phase 1** (only needs a provider account for SMS/WhatsApp; email can use an existing transactional email key) and **Phase 2** (no external dependency) in parallel. Add **Phase 5 prescription tab** as a small quick win. Host backend (Phase 7) before any patient-facing feature.

## Open decisions for the user

1. Which messaging channel first: email, SMS, or WhatsApp? (Provider needed.)
2. Online payments: yes/no, and which provider for Pakistan?
3. Patient portal: high priority or later?
4. Urdu/RTL support: needed for launch or later?
