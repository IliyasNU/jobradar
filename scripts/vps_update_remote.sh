#!/usr/bin/env bash
# Runs ON THE VPS: uploaded and started by scripts/vps_update.py. Never prints .env values.
# Arguments: <stamp> <app_dir> <archive_path|-> <mode: check|update>
set -euo pipefail
umask 077
STAMP="$1"
APP="$2"
ARCHIVE="$3"
MODE="$4"
BEFORE_REVISION=""
ITEMS="src config scripts migrations alembic.ini compose.yaml pyproject.toml uv.lock .env.example Dockerfile README.md docs"
export COMPOSE_PROJECT_NAME=jobradar
STAGE="$APP/.update-$STAMP"
STEP="start"
TAGGED=0
DEPLOY_STARTED=0

dc() { docker compose --env-file .env "$@"; }
sql() { dc exec -T db psql -U jobradar -d jobradar -At -c "$1" < /dev/null; }
step() { STEP="$1"; echo; echo "### $1"; }

brave_summary() {
  BRAVE_JSON="$(sql "select value::text from application_settings where key='brave_request_budget'")" \
    python3 - <<'PY'
import json, os
from datetime import datetime, timedelta, timezone
raw = os.environ.get("BRAVE_JSON", "").strip()
if not raw:
    print("brave: no counter yet")
else:
    state = json.loads(raw)
    now = datetime.now(timezone.utc)
    recent = [
        t for t in state.get("requests", [])
        if datetime.fromisoformat(t) > now - timedelta(days=31)
    ]
    print(
        "brave: %d requests reserved in 31 days; next collection %s"
        % (len(recent), state.get("next_collection_at"))
    )
PY
}

state_report() {
  dc ps --format '{{.Service}}: {{.State}} {{.Health}}'
  echo "alembic: $(sql 'select version_num from alembic_version')"
  echo "vacancies: $(sql 'select count(*) from vacancies'); deliveries sent: $(sql "select count(*) from notification_history where status='sent'")"
  brave_summary
}

rollback() {
  echo
  echo "!!! Update failed during: $STEP. Rolling back to the previous image and files."
  set +e
  # Return the schema to exactly the revision the previous image was running with.
  if [ -n "$BEFORE_REVISION" ] && [ "$(sql 'select version_num from alembic_version')" != "$BEFORE_REVISION" ]; then
    dc run --rm migrate alembic downgrade "$BEFORE_REVISION" < /dev/null
  fi
  docker tag "jobradar:before-$STAMP" jobradar:local
  if [ -f "backups/code-$STAMP.tar.gz" ]; then tar xzf "backups/code-$STAMP.tar.gz"; fi
  dc up -d --wait --wait-timeout 180 api worker
  state_report
  echo "Rollback finished. Backups kept in $APP/backups (stamp $STAMP)."
}

cleanup() {
  rc=$?
  if [ "$rc" -ne 0 ]; then
    if [ "$DEPLOY_STARTED" = 1 ]; then
      rollback
    elif [ "$TAGGED" = 1 ]; then
      # Running containers were never touched; keep jobradar:local pointing at them.
      docker tag "jobradar:before-$STAMP" jobradar:local
      echo "!!! Failed during: $STEP before deployment; services unchanged."
    fi
  fi
  rm -rf "$STAGE"
  case "$ARCHIVE" in /tmp/jobradar-update-*.tar.gz) rm -f "$ARCHIVE" ;; esac
  rm -f "/tmp/jobradar-update-$STAMP.sh"
}
trap cleanup EXIT
cd "$APP"

step "Current state"
state_report
BEFORE_REVISION="$(sql 'select version_num from alembic_version')"
test -n "$BEFORE_REVISION"
if [ "$MODE" = "check" ]; then
  echo "Check only: nothing changed."
  exit 0
fi

step "Backup database and .env"
mkdir -p backups
chmod 700 backups
dc exec -T db pg_dump -U jobradar -d jobradar -Fc < /dev/null > "backups/jobradar-$STAMP.dump"
test -s "backups/jobradar-$STAMP.dump"
dc exec -T db pg_restore -l < "backups/jobradar-$STAMP.dump" > /dev/null
cp -p .env "backups/env-$STAMP"
chmod 600 "backups/jobradar-$STAMP.dump" "backups/env-$STAMP"
# shellcheck disable=SC2086
tar czf "backups/code-$STAMP.tar.gz" --ignore-failed-read $ITEMS 2>/dev/null || true
echo "backup: backups/jobradar-$STAMP.dump ($(du -h "backups/jobradar-$STAMP.dump" | cut -f1)), readable by pg_restore"
echo "backup: backups/env-$STAMP (0600) and backups/code-$STAMP.tar.gz"

step "Build updated image (COPY layers only, no network)"
mkdir -p "$STAGE"
tar xzf "$ARCHIVE" -C "$STAGE" --no-same-owner
docker tag jobradar:local "jobradar:before-$STAMP"
TAGGED=1
CURRENT_LOCK=$(docker run --rm --network none --entrypoint sha256sum jobradar:local /app/uv.lock | cut -d' ' -f1)
NEW_LOCK=$(sha256sum "$STAGE/uv.lock" | cut -d' ' -f1)
if [ "$CURRENT_LOCK" != "$NEW_LOCK" ]; then
  echo "Dependencies changed (uv.lock differs): a full image build is required. Nothing changed."
  exit 1
fi
cat > "$STAGE/Dockerfile.update" <<EOF
FROM jobradar:before-$STAMP
USER root
RUN rm -rf /app/src /app/migrations /app/scripts /app/config
COPY src /app/src
COPY migrations /app/migrations
COPY scripts /app/scripts
COPY config /app/config
COPY alembic.ini .env.example compose.yaml pyproject.toml uv.lock /app/
RUN chown -R jobradar:jobradar /app/src /app/migrations /app/scripts /app/config \
 && chmod -R a+rX /app/src /app/migrations /app/scripts /app/config
USER jobradar
EOF
docker build --network none -q -f "$STAGE/Dockerfile.update" -t jobradar:local "$STAGE"
docker run --rm --network none jobradar:local python -c \
  "import jobradar.providers.feeds, jobradar.quality, jobradar.worker, jobradar.api; print('image import check: ok')"

step "Deploy (stop api/worker, migrate, start with health checks)"
DEPLOY_STARTED=1
DEPLOY_TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
for item in $ITEMS; do
  if [ -e "$STAGE/$item" ]; then rm -rf "${APP:?}/$item.new"; cp -a "$STAGE/$item" "$APP/$item.new"; fi
done
for item in $ITEMS; do
  if [ -e "$APP/$item.new" ]; then rm -rf "${APP:?}/$item"; mv "$APP/$item.new" "$APP/$item"; fi
done
# config is bind-mounted read-only into containers that run as UID 10001.
chmod -R a+rX config
python3 scripts/deploy.py --skip-build --with-worker --update < /dev/null
echo "alembic: $(sql 'select version_num from alembic_version')"

step "Wait for the worker's startup collection (real sources, up to 15 min)"
for _ in $(seq 1 90); do
  ROW=$(sql "select status from collection_runs where started_at >= '$DEPLOY_TS' order by id desc limit 1")
  if [ -n "$ROW" ] && [ "$ROW" != "running" ]; then break; fi
  sleep 10
done
# From here on only reporting: never roll back because of a report command.
DEPLOY_STARTED=0
set +e
sql "select id || ' | ' || status || ' | collected ' || collected || ' | stored ' || stored || ' | ' || coalesce(error_type, '')
     from collection_runs where started_at >= '$DEPLOY_TS' order by id" | sed 's/^/run: /'

step "Per-source diagnostics"
HEALTH_JSON="$(sql "select value::text from application_settings where key='source_health'")" \
  python3 - <<'PY'
import json, os
health = json.loads(os.environ.get("HEALTH_JSON") or "{}")
for source, e in sorted(health.items()):
    line = "%s: %s | fetched %s | fresh %s | stored %s | new %s | new matching %s | next attempt %s" % (
        source, e.get("status"), e.get("fetched", "-"), e.get("collected", 0),
        e.get("stored", 0), e.get("new", 0), e.get("new_matching", 0),
        e.get("next_attempt_at") or "at the next scheduled collection",
    )
    if e.get("status") in ("failed", "cooldown"):
        line += " | error: %s" % e.get("last_error")
    print(line)
PY

step "Eligible vacancies (score >= 70, last 7 days, one per posting) by source"
sql "select v.source || ': ' || count(*) from vacancies v where v.is_active and v.relevance_score >= 70
     and coalesce(v.published_at, v.collected_at) >= now() - interval '7 days'
     and not exists (select 1 from vacancies o where o.fingerprint = v.fingerprint and o.id <> v.id
       and (o.source <> v.source or v.source = 'telegram') and o.is_active and o.relevance_score >= 70
       and coalesce(o.published_at, o.collected_at) >= now() - interval '7 days'
       and (o.source_rank < v.source_rank or (o.source_rank = v.source_rank and o.id < v.id)))
     group by v.source order by count(*) desc" | sed 's/^/eligible: /'
echo "rows with a cross-source copy: $(sql "select count(*) from vacancies v where exists (select 1 from vacancies o where o.fingerprint = v.fingerprint and o.id <> v.id and (o.source <> v.source or v.source = 'telegram'))")"

step "New vacancies stored since the update (score >= 55)"
sql "select relevance_score || ' | ' || source || ' | ' || left(title, 70) || ' | ' || coalesce(company, '-')
     || ' | ' || left(coalesce(location, '-'), 40) from vacancies where collected_at >= '$DEPLOY_TS'
     and relevance_score >= 55 order by relevance_score desc, id limit 40" | sed 's/^/new: /'

step "Health and resources"
state_report
PORT=$(grep -E '^API_PORT=' .env | head -1 | cut -d= -f2 | tr -dc '0-9')
PORT=${PORT:-8000}
echo "GET /health: $(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$PORT/health")"
echo "GET /ready: $(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$PORT/ready")"
echo "worker heartbeat: $(sql "select value::text from application_settings where key='worker_heartbeat'")"
free -m | sed -n '1,3p'
docker stats --no-stream --format '{{.Name}}: {{.MemUsage}}'

step "Reachability re-check from the VPS (one request each, no bypass)"
for url in https://impact.astanahub.com/robots.txt https://kolesa.group/robots.txt https://kolesa.group/; do
  echo "$url -> HTTP $(curl -s -o /dev/null -w '%{http_code}' --max-time 15 -A 'JobRadar/0.2 (personal job alerts)' "$url")"
done

echo
echo "Update finished. Rollback image: jobradar:before-$STAMP; backups in $APP/backups (stamp $STAMP)."
