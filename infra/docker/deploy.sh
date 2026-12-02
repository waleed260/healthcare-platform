#!/usr/bin/env bash
# Deploy the API + worker from origin/main with a private env file, refusing anything risky.
#   infra/docker/deploy.sh [path/to/docker.env]      (default: ./docker.env)
# Stops before touching containers when: the checkout is not exactly origin/main or has local
# changes, the env file is missing a required secret or still uses a public dev key, or the
# database is on a migration this checkout does not contain (old code would fail to migrate).
set -euo pipefail
cd "$(dirname "$0")/../.."
ENV_FILE="${1:-docker.env}"
# Shell exports win over --env-file in compose interpolation; make the env file authoritative.
unset APP_ENV SESSION_HMAC_KEY FIELD_ENCRYPTION_KEYS CSRF_ALLOWED_ORIGINS CORS_ORIGINS PUBLIC_APP_URL COOKIE_DOMAIN
fail() { printf 'deploy refused: %b\n' "$*" >&2; exit 1; }

git fetch -q origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || fail "checkout is not origin/main (run: git checkout --detach origin/main)"
# next-env.d.ts is rewritten by every `next dev`; anything else uncommitted would ship unreviewed code.
dirty=$(git status --porcelain --untracked-files=no | grep -v ' apps/web/next-env.d.ts$' || true)
[ -z "$dirty" ] || fail "uncommitted changes:\n$dirty"

[ -f "$ENV_FILE" ] || fail "$ENV_FILE not found"
[ "$(stat -c %a "$ENV_FILE")" = 600 ] || fail "$ENV_FILE must be mode 600"
value() { grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2-; }
for name in APP_ENV SESSION_HMAC_KEY FIELD_ENCRYPTION_KEYS CSRF_ALLOWED_ORIGINS CORS_ORIGINS PUBLIC_APP_URL; do
  [ -n "$(value "$name")" ] || fail "$name is not set in $ENV_FILE"
done
case "$(value APP_ENV)" in staging|production) ;; *) fail "APP_ENV must be staging or production" ;; esac
grep -q "local-development-session-hmac-key-change-me" "$ENV_FILE" && fail "public dev SESSION_HMAC_KEY in $ENV_FILE"
[ "$(value FIELD_ENCRYPTION_KEYS | cut -d, -f1)" != "l9E3deCfohbclkEMS8_mxCcgi-71x5H_f1f8sOmr1Jo=" ] || fail "public dev key is the active FIELD_ENCRYPTION_KEYS key"

if docker compose --env-file "$ENV_FILE" ps --status running db -q | grep -q .; then
  db_rev=$(docker compose --env-file "$ENV_FILE" exec -T db psql -U healthcare_migrator -d healthcare -tAc "SELECT version_num FROM alembic_version" 2>/dev/null | tr -d '[:space:]' || true)
  if [ -n "$db_rev" ] && ! grep -rqs "^revision = \"$db_rev\"" apps/api/migrations/versions; then
    fail "database is at $db_rev, which this checkout does not contain"
  fi
fi

docker compose --env-file "$ENV_FILE" up -d --build migrate api worker
for _ in $(seq 1 60); do
  state=$(docker compose --env-file "$ENV_FILE" ps -a --format '{{.Service}} {{.State}} {{.ExitCode}}' | grep '^migrate ' || true)
  case "$state" in
    "migrate exited 0") break ;;
    "migrate exited "*) docker compose --env-file "$ENV_FILE" logs --tail 30 migrate; fail "migration failed: $state" ;;
  esac
  sleep 3
done
# Probe only once the container reports healthy, so the checks do not race API startup.
api_id=$(docker compose --env-file "$ENV_FILE" ps -q api)
for _ in $(seq 1 40); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$api_id")" = healthy ] && break
  sleep 3
done
[ "$(docker inspect -f '{{.State.Health.Status}}' "$api_id")" = healthy ] || { docker compose --env-file "$ENV_FILE" logs --tail 30 api; fail "api did not become healthy"; }
# The worker has no healthcheck; a crash-loop shows up as restarts within a few seconds.
sleep 15
worker_id=$(docker compose --env-file "$ENV_FILE" ps -q worker)
[ -n "$worker_id" ] && [ "$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$worker_id")" = "running 0" ] \
  || { docker compose --env-file "$ENV_FILE" logs --tail 30 worker; fail "worker is not running cleanly"; }
echo "worker        ok"
bash infra/verify_deploy.sh http://127.0.0.1:8000
echo "deployed $(git rev-parse --short HEAD) with APP_ENV=$(value APP_ENV)"
