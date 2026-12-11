# Clinic branding, per-clinic forms, and the Website tab — implementation plan

Status: proposed. Owner: clinic SaaS. Scope: fix the wrong names on the encounter
summary, give every clinic its own branded public forms with share tokens, and repair
the Website tab so it is actually usable and creative.

## What the user reported

1. Encounter #1's summary is not generated correctly: the platform admin's name shows
   up in the discharge/signature areas.
2. Clinics must own their identity. Every clinic sells to its own patients, so each
   needs its own forms, its own share tokens, its own (stylish) name and branding.
   Right now the clinic name is missing from the form, so patients do not see a
   trusted clinic identity.
3. The Website tab is broken — little logic works, nothing feels creative, and a
   clinic owner would not know how to publish a site from it.

## Evidence gathered (verified against code and the live local DB)

- Print summary header uses `useClinicName()` (`/api/v1/clinic/context`), which only
  reads `clinics.name`; there is no logo, address, or phone, and the fallback is the
  product brand `care/fully`
  (`apps/web/app/(authenticated)/encounters/[encounterId]/page.tsx:996,1137`).
- The signature block prints `enc.discharged_by_name` / `enc.finalized_by_name`
  (`page.tsx:1119–1135`). Those columns are set from `:actor` — the session user —
  in `apps/api/app/modules/encounters/routes.py:381,441`. A platform admin doing
  support or onboarding therefore becomes "DISCHARGED BY".
- `GET /api/v1/encounters/{id}/print` already joins `clinics` and returns
  `clinic_name` (`routes.py:570–600`), but the frontend never consumes it.
- The `clinics` table has no branding columns:
  `id, name, slug, status, timezone, locale, created_at, updated_at, archived_at,
  version, retention_policy_id, onboarding_completed_at, default_currency`.
- Public form payload returns only `id, name, fields, success_message`
  (`apps/api/app/modules/website_content/routes.py:111`), so a standalone form has no
  clinic identity. `website_forms` has no share token and no public slug.
- Public forms are fetched by clinic slug + form UUID; there is no tokenised,
  revocable share link and no share/copy UI in the builder.
- The Website editor (`apps/web/app/(authenticated)/website/page.tsx`, 1,269 lines)
  is wired to real APIs (pages, sections, themes, SEO, library, publish, rollback),
  but it depends on `GET /api/v1/websites/{id}/themes`, which queries
  `theme_instances`.
- **Local dev DB drift (P0 blocker):** the `healthcare` database is stamped at
  `0104_drop_leads_appointment_id` and has no `theme_instances` table, so
  `alembic upgrade head` fails at `0105_fix_theme_instances_nullif` and the themes
  endpoint errors. A fresh DB migrated from zero reaches `0109` cleanly, so the code
  is fine and the local DB is the damaged copy.

## P0 — Repair the local dev DB and unblock the Website tab

1. Back up the dev DB (`pg_dump healthcare`).
2. Preferred repair: recreate `healthcare` from migrations (`alembic upgrade head`)
   and re-run `scripts/seed_demo.py` twice. This is the only repair that also fixes
   every other table the restored snapshot lost, and it is cheap for a dev DB.
   - If the user has real local data to preserve, do **not** recreate: create only
     `theme_instances` by re-running the DDL from `0022_theme_instances.py`, then
     `alembic upgrade head` from `0104`. Confirm `theme_instances` policy matches the
     `NULLIF(...)` form that `0105` installs.
3. Verify: `alembic current` = `0109`, `GET /websites/{id}/themes` returns 200, the
   Website tab renders its Themes panel.

Acceptance: migrations apply cleanly on the dev DB; no table the app queries is
missing; `theme_instances` has forced RLS and the `NULLIF` policy.

## P1 — Correct identity on the encounter summary/print

Root cause: clinical signatures are rendered from the acting account, and clinic
identity is a name-only context fetch.

1. **Single source of clinic branding.** One Alembic migration (`0110`) adds to
   `clinics`: `logo_media_id` (FK to `website_media`), `address_line`, `phone`,
   `email`. Keep them on `clinics`, not in a second brand JSON, so print, forms, and
   the website read the same values.
2. **Clinic profile settings UI** (Manage → Clinic profile): name, logo upload
   (reuse `POST /api/v1/websites/media/upload`), address, phone, email. Permission:
   `clinic.update`, CSRF + origin as usual.
3. **Print payload** (`GET /encounters/{id}/print`): return clinic name, logo URL,
   address, phone, email, doctor `public_name`/`specialty`, and an explicit
   `discharged_by_role` / `finalized_by_role` derived from `user_roles`.
4. **Summary rendering**: replace the bare name header with a letterhead (logo,
   clinic name, branch, address/phone), keep "Examined by" = treating doctor, and
   render "Discharged by"/"Finalized by" only for clinical staff. Never print a
   platform-admin or support-access account; when the actor is platform staff show
   the treating doctor instead and keep the audit trail in `audit_events`.
5. **Tests**: integration test asserting the print payload never exposes a platform
   admin as `discharged_by`; e2e test asserting the letterhead shows the clinic name
   and logo and the signature shows the doctor.

Acceptance: a clinic with branding prints a branded summary; a platform admin
performing discharge does not appear as a clinical signatory.

## P2 — Per-clinic public forms with share tokens

1. Migration (`0111`) adds to `website_forms`:
   `public_slug text unique`, `public_token_hash bytea`, `token_hint text`,
   `token_rotated_at`, `expires_at`, plus index on `public_slug`.
2. New public routes:
   - `GET /api/v1/public/forms/{public_slug}` → clinic name, logo, phone, brand
     tokens, form fields, success message.
   - `POST /api/v1/public/forms/{public_slug}/submit` → same validation and rate
     limits as today, honeypot field, 404 for revoked/expired tokens.
   Keep the existing slug+UUID routes for embedded forms; token URLs are for sharing.
3. Builder UI (`/content` forms panel): "Share" button → copy link + QR, "Rotate
   link", "Revoke", "Preview form". Show the clinic name/logo preview so owners see
   exactly what patients see.
4. Standalone branded page `apps/web/app/f/[slug]/page.tsx` (and keep embed support):
   letterhead with clinic logo/name/phone, themed inputs, success state, no app
   chrome, `noindex` unless the clinic opts in.
5. Per-clinic isolation tests: token from clinic A cannot fetch or submit clinic B;
   revoked token 404; submit still creates a lead/appointment with the right
   `clinic_id`; RLS contract stays green.

Acceptance: each clinic copies its own stylish, clinic-branded form link; the link
works without login; submitting creates the lead in that clinic only.

## P3 — Website tab: make it usable and creative

1. **Audit, not guesswork.** Run `website-visual.spec.ts` plus a manual pass on a
   seeded clinic: create site → edit hero → add section → publish → preview.
   Log every dead control, every action that needs an unexplained save, and every
   failure state.
2. **Fix P0 first** (above); many "nothing works" reports are the missing
   `theme_instances` table behind the Themes panel.
3. **Onboarding**: template gallery with real rendered thumbnails instead of a bare
   `<select>`; first-run checklist (pick template → edit hero → add booking form →
   publish); clear "draft vs published" state.
4. **Interaction quality**: autosave with dirty indicator, undo/redo for section
   edits, visible save/publish feedback, section library previews, inline form
   insertion ("Add form" where forms are shared), and a mobile-friendly editor.
5. **Creative direction**: use the `frontend-design` / `ui-ux-pro-max` skills for the
   builder chrome (typography, spacing, empty states, section thumbnails). Do not
   invent a new design system — extend the existing `wb-*` classes.
6. **Tests**: extend `website-visual.spec.ts` with one full journey (template →
   edit → publish → public page shows the change) and keep the empty-state test.

Acceptance: a first-time clinic owner can create, edit, preview, and publish a site
without help, and the public page reflects it.

## Order and dependencies

- P0 first — it is a hard blocker and likely explains the Website tab report.
- P1 and P2 both depend on the `clinics` branding columns; land the migration and
  settings UI once, then reuse it for print and forms.
- P3 polish comes after P0/P1/P2 so the builder can show real clinic branding and
  the new form tokens.

## Risks / decisions to confirm

- Recreating the dev DB deletes local data; only do it with explicit approval or a
  dump. The alternative (replaying `0022` DDL) is smaller but leaves other lost
  snapshot objects unfixed.
- Signature semantics: printing the treating doctor instead of the platform actor
  is a display decision; the audit log keeps the true actor.
- Public form tokens are shareable secrets: store a hash, show the link once, allow
  rotation and revocation.
