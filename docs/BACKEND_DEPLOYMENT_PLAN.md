# Backend Full Deployment Plan (no card)

Status (2026-12-29): **Steps A and B done; Step C blocked on Render billing/login** — user chose
**Render only** as the API host (no Railway / HF Spaces) and asked to complete the backend plan/
code first and deploy at the end. Render showed a "Payment Information Required / Add Card" modal
($1 temporary authorization) on this account during the Dec 21 attempt; a card must be on file or
the user must sign in and complete the step. Neon staging DB is at `0112_search_trgm_indexes`;
code head is `0113_appointment_series` (upgrade runs on first boot via `RUN_MIGRATIONS_ON_START`). User chose to
deploy as **staging first** (`STORAGE_BACKEND=local`); Supabase storage, Sentry and
`COOKIE_DOMAIN` stay as production blockers for later. Website tab stays allowlisted to
the owner account in `WEBSITE_ACCESS_EMAILS` (value only in `.env.deploy.local`). Vercel URL
`https://web-eight-flax-pmiw08soee.vercel.app` answered HTTP 200 on 2026-12-29 and matches
the staging origins in `.env.deploy.local`.

## 1. Backend readiness (verified)

| Check | Result | Evidence |
|---|---|---|
| Backend test suite against local Postgres | **PASS** — 510 passed, 10 skipped | `.venv/bin/python -m pytest -q` with `.env` loaded; skips need a `healthcare_test*` DB name |
| Multi-process session revocation tests (`test_session_revocation.py`) | **PASS** — 10 passed | run with `TEST_ADMIN_DATABASE_URL`/`TEST_DATABASE_URL` pointing at the local `healthcare_test` DB (migrated to head) and `APP_ENV=test` |
| Ruff F/E9 (real errors) | **PASS** — 0 findings | `.venv/bin/python -m ruff check --select F,E9 app` |
| Runtime starts and health checks answer | **PASS** — `/health/ready` 200 `{"status":"ready"}`, `/health/live` 200, `/openapi.json` 200 | local uvicorn on :8011 against local Postgres |
| RLS contract | **PASS** — 113 forced tables + policies | `alembic upgrade head --sql` → `infra/check_rls_contract.py` |
| OpenAPI / TS contract drift | **PASS** — no diff | `python3 packages/contracts/generate_types.py` |
| Docker image builds, worker jobs import | **PASS** (earlier run) | see `RENDER_PREDEPLOY_CHECKLIST.md` rows 1–9 |
| Production code changes needed | **None found** | — |

No backend code change is pending. The remaining work is account setup + deploy + live checks.

## 2. Target host: Render only (user decision)

Render is the only API host for this project; Railway and Hugging Face Spaces are dropped.
`render.yaml` (Blueprint) and the `RENDER_*.md` audits are ready as-is. The known blocker is
Render's **"Payment Information Required / Add Card"** modal ($1 temporary authorization) seen
on Blueprint, manual Web Service, and Postgres during the Dec 21 attempt. Without a card on file
no Render service can be created on this account.

## 3. Stack

- **Database: Neon Free** — already provisioned (resource `healthcare-db`, Frankfurt).
- **App host: Render** — Blueprint from `render.yaml` (Docker, root `apps/api`, Free plan,
  Frankfurt, health check `/health/ready`, `PORT=10000`, `WEB_CONCURRENCY=1`).

The backend is host-agnostic: `Dockerfile` reads `$PORT` (default 8000), runs migrations when
`RUN_MIGRATIONS_ON_START=true`, and starts the in-process worker when `RUN_WORKER_IN_PROCESS=true`.

## 4. Steps

### Step A — Neon database (DONE, 2026-12-21)

Done via the Vercel marketplace Neon integration (Free plan `free_v3`, region `fra1`,
resource `healthcare-db`, Neon project `jolly-hall-03595131`, no card):

- `infra/neon/provision.sh` ran against the Neon direct owner URL: runtime role
  `healthcare_runtime` created, all migrations applied (alembic head
  `0111_website_form_share_links`, PostgreSQL 18.7).
- Checks passed: runtime SELECT on every public table, `runtime read plans: 2`,
  `runtime can INSERT clinics: true`, `runtime role owns tables: 0`.
- A platform-admin account was created for the owner email (value and password only in the
local gitignored `.env.deploy.local`; change the password on first login).
- The resource was disconnected from the frontend Vercel project after pulling credentials, so
no DB env vars remain on the frontend project.
- Local staging env (pooled runtime `DATABASE_URL`, direct owner
  `DATABASE_MIGRATION_URL`, session/encryption keys) is stored in gitignored
  `.env.deploy.local`. App boot against Neon with `APP_ENV=staging` passed: `/health/ready`
  200 `{"status":"ready"}`, `/health/live` 200, pool warmed, embedded scan worker started.

Original manual steps (kept for reference / re-provisioning):

1. Sign in at https://console.neon.tech (GitHub or email). Create a project (region close to
   the app; EU/Frankfurt preferred).
2. Copy two connection strings from the Neon dashboard:
   - **Pooled** (`-pooler` host), owner role → used once for setup.
   - **Direct** (no `-pooler`), owner role → `OWNER_URL` for provisioning.
3. Create the least-privilege runtime role, apply all migrations as owner, and verify grants:

   ```bash
   OWNER_URL='postgresql://OWNER:PW@ep-xxx.eu-central-1.aws.neon.tech/DB?sslmode=require' \
   RUNTIME_PASSWORD='<random-password>' \
   bash infra/neon/provision.sh
   ```

   Expected: `alembic head: 0111_website_form_share_links`, runtime SELECT ok on every table.
4. Build the two app URLs:
   - `DATABASE_URL` = pooled host, user `healthcare_runtime`, `RUNTIME_PASSWORD`,
     `?sslmode=require` (app runtime).
   - `DATABASE_MIGRATION_URL` = direct host, owner role, `?sslmode=require` (migrations).

### Step B — secrets and frontend URLs (DONE, 2026-12-21)

Generated and stored in the gitignored `.env.deploy.local` (never committed). Values:
`APP_ENV=staging`, `WEB_CONCURRENCY=1`, `DB_POOL_SIZE=3`, `DB_MAX_OVERFLOW=5`,
`DATABASE_CONNECT_TIMEOUT=10`, `SESSION_HMAC_KEY`, `FIELD_ENCRYPTION_KEYS`,
`CSRF_ALLOWED_ORIGINS`/`CORS_ORIGINS`/`PUBLIC_APP_URL` set to the Vercel production URL,
`FORWARDED_ALLOW_IPS=*` with `ALLOW_WILDCARD_FORWARDED_IPS=true`,
`RUN_MIGRATIONS_ON_START=true`, `RUN_WORKER_IN_PROCESS=true`, `STORAGE_BACKEND=local`,
`PORT=7860`.

Generate once (store in a password manager; never commit):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"                 # SESSION_HMAC_KEY
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # FIELD_ENCRYPTION_KEYS
```

Frontend origin (current Vercel URL): `https://web-eight-flax-pmiw08soee.vercel.app`

| Variable | Value |
|---|---|
| `APP_ENV` | `staging` |
| `PORT` | host's port (`7860` on HF Spaces, `10000` on Render, host-set `$PORT` otherwise) |
| `WEB_CONCURRENCY` | `1` (one worker thread) |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `3` / `5` |
| `DATABASE_CONNECT_TIMEOUT` | `10` |
| `DATABASE_URL` | Neon pooled runtime URL |
| `DATABASE_MIGRATION_URL` | Neon direct owner URL |
| `SESSION_HMAC_KEY` | generated private value |
| `FIELD_ENCRYPTION_KEYS` | generated Fernet key |
| `COOKIE_DOMAIN` | empty string |
| `CSRF_ALLOWED_ORIGINS` | `https://web-eight-flax-pmiw08soee.vercel.app` |
| `CORS_ORIGINS` | `https://web-eight-flax-pmiw08soee.vercel.app` |
| `PUBLIC_APP_URL` | `https://web-eight-flax-pmiw08soee.vercel.app` |
| `FORWARDED_ALLOW_IPS` | `*` (host proxy) |
| `ALLOW_WILDCARD_FORWARDED_IPS` | `true` |
| `RUN_MIGRATIONS_ON_START` | `true` (first boot; can set `false` after) |
| `RUN_WORKER_IN_PROCESS` | `true` |
| `STORAGE_BACKEND` | `local` (staging only — see risks) |

### Step C — deploy the API container on Render (BLOCKED: card / login)

Remaining action: add a card to the Render account (or sign in and complete the $1 verification),
then create the Blueprint service from `render.yaml`.

1. Render Dashboard → **New → Blueprint** → repo `waleed260/healthcare-platform`, branch `main`
   (or **New → Web Service** with root `apps/api`, Dockerfile `./Dockerfile`, Free plan, region
   Frankfurt, health check `/health/ready`).
2. Enter the secret env vars from Step B (all `sync: false` keys in `render.yaml`: `DATABASE_URL`,
   `DATABASE_MIGRATION_URL`, `SESSION_HMAC_KEY`, `FIELD_ENCRYPTION_KEYS`, `COOKIE_DOMAIN`,
   `CSRF_ALLOWED_ORIGINS`, `CORS_ORIGINS`, `PUBLIC_APP_URL`; `SENTRY_DSN` for error tracking and optional Google keys).
3. Deploy; first boot log must show `[entrypoint] applying migrations` (to `0113_appointment_series`),
   `connection_pool_warmed`, `embedded_scan_worker_started`.

### Step D — live verification (NOT STARTED — needs Step C URL)

1. `curl https://<api-host>/health/live` → 200.
2. `curl https://<api-host>/health/ready` → 200 `{"status":"ready"}` (proves DB + storage).
3. Host logs: migrations applied to `0113_appointment_series`, worker started, pool warmed.
4. Vercel project → Settings → Environment Variables → `API_URL=https://<api-host>` and
   `NEXT_PUBLIC_SENTRY_DSN=<same Sentry DSN>` → redeploy. Optional for readable stack traces:
   `SENTRY_ORG`, `SENTRY_PROJECT`, `SENTRY_AUTH_TOKEN`.
5. Login from the Vercel site (desktop) and from a phone/other device with the laptop off.
6. Create/update one record, reload, confirm it persisted.

## 5. Known limitations / risks

- `STORAGE_BACKEND=local` writes uploads to `/tmp` inside the container. Files are lost on
  restart/redeploy. Acceptable for staging; production needs `STORAGE_BACKEND=supabase` +
  bucket credentials.
- `APP_ENV=staging` skips strict production secret checks. Real production needs
  `APP_ENV=production`, Supabase storage, Sentry DSN, and HTTPS origins.
- API Sentry is active only when `SENTRY_DSN` is set; web Sentry is active only when
  `NEXT_PUBLIC_SENTRY_DSN` is set. Without a DSN both stay disabled (no errors sent).
- Render Free sleeps after 15 minutes idle; the first request after sleep is slow.
- Multi-process session-revocation tests skip on the default `healthcare` DB; they pass
  (10/10) against a `healthcare_test*` DB. This is a test-environment switch, not a code failure.
- Render deployment needs a card on file for the $1 verification step; no service exists yet.
