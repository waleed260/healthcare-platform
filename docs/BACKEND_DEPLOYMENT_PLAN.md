# Backend Full Deployment Plan (no card)

Status (2026-12-29): **Steps A and B done; Step C blocked on a host account login** — user asked
to complete the backend plan/code first and deploy at the end, and **no payment card** may be
added. Neon staging DB is now at `0112_search_trgm_indexes` (same as code head). User chose to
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

## 2. Why not Render

Render shows **"Payment Information Required / Add Card"** ($1 temporary authorization) on
Blueprint, manual Web Service, and Postgres — even for the Free plan and even though Render's
public docs say a card is not needed to start. This account cannot deploy there without a card.

`render.yaml` and the `RENDER_*.md` audits stay valid. If a card is ever allowed, that path is
ready as-is. Until then use the no-card path below.

## 3. No-card target

- **Database: Neon Free** — no card, permanent free plan, Postgres 16, pooled + direct URLs.
- **App host: any Docker host that needs no card.** Recommended first try: **Hugging Face
  Spaces (Docker, free CPU)** — established provider, sleeps on idle, wakes on the next HTTP
  request, secrets via Space settings, app port set with `PORT=7860`.
  - Fallbacks: **Railway Free** (no card, $5 usage credit/month, Dockerfile + root dir
    `apps/api`) or **blitz.cloud Free** (no card, 512 MB, EU; note: free apps sleep after 30
    min and only a browser visit wakes them — may not fit API calls from Vercel).
  - Not usable without card: Render (this account), Koyeb ($29 hold), Fly.io.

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

### Step C — deploy the API container (BLOCKED: host login needed)

No usable host account is logged in on this machine yet. HTTP check: `huggingface.co`
responds 200 to curl but the Chrome profile got a CloudFront 403 in Playwright; Railway needs a
GitHub/email login that is not present in the copied Chrome profile; the Vercel account has no
marketplace hosting product. Remaining action: sign in to Railway (or Hugging Face) in the
user's Chrome, or provide a host token, then deploy from `main`.

**HF Spaces (recommended no-card):**
1. Create a new Space → SDK **Docker** → CPU Basic (free).
2. Space repo needs the Dockerfile at its root. Use `apps/api` as the build context (either
   push `apps/api` as the Space repo or add a thin root Dockerfile that copies `apps/api`,
   keeping `scripts/docker-entrypoint.sh` as entrypoint).
3. Add all variables from Step B in Space Settings → Variables and secrets.
4. Build/restart; first boot log must show `[entrypoint] applying migrations`,
   `connection_pool_warmed`, `embedded_scan_worker_started`.

**Railway fallback:** New Project → Deploy from GitHub → repo
`waleed260/healthcare-platform`, branch `main`; set Root Directory `apps/api`; Dockerfile build;
add variables from Step B (leave `PORT` unset so Railway injects it).

### Step D — live verification (NOT STARTED — needs Step C URL)

1. `curl https://<api-host>/health/live` → 200.
2. `curl https://<api-host>/health/ready` → 200 `{"status":"ready"}` (proves DB + storage).
3. Host logs: migrations applied to `0111`, worker started, pool warmed.
4. Vercel project → Settings → Environment Variables → `API_URL=https://<api-host>` → redeploy.
5. Login from the Vercel site (desktop) and from a phone/other device with the laptop off.
6. Create/update one record, reload, confirm it persisted.

## 5. Known limitations / risks

- `STORAGE_BACKEND=local` writes uploads to `/tmp` inside the container. Files are lost on
  restart/redeploy. Acceptable for staging; production needs `STORAGE_BACKEND=supabase` +
  bucket credentials.
- `APP_ENV=staging` skips strict production secret checks. Real production needs
  `APP_ENV=production`, Supabase storage, Sentry DSN, and HTTPS origins.
- Free hosts sleep on idle; first request after sleep is slow. HF Spaces wake on any HTTP
  request; blitz.cloud free only wakes on a browser visit (bad for Vercel proxy calls).
- Multi-process session-revocation tests skip on the default `healthcare` DB; they pass
  (10/10) against a `healthcare_test*` DB. This is a test-environment switch, not a code failure.
- No card is added at any step. No account was created for this plan yet.
