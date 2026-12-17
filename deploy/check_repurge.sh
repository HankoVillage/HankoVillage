#!/usr/bin/env bash
# Paper A, step 6: re-purge after a REAL backup (deploy/backup_snapshot.sh) and pg_restore.
# THROWAWAY container only: it creates and drops the databases rp_live and rp_restored.
#
#   CONTAINER=pgtt-db IMAGE=pgtt-api NETWORK=pgtt-net deploy/check_repurge.sh
#
# Phases (backend/scripts/check_repurge_phases.py): setup -> backup -> withdraw -> restore -> verify.
set -uo pipefail
C="${CONTAINER:-pgtt-db}"; IMAGE="${IMAGE:-pgtt-api}"; NET="${NETWORK:-pgtt-net}"
HERE="$(cd "$(dirname "$0")" && pwd)"
RP="$PWD/repurge-check-$(date -u +%Y%m%dT%H%M%SZ)"   # new folder each run (records, photos, dump)
mkdir -p "$RP/records" "$RP/photos"
PGUSER_=$(docker exec "$C" printenv POSTGRES_USER)
PW=$(docker exec "$C" printenv POSTGRES_PASSWORD)
JA=$(openssl rand -hex 32); JS=$(openssl rand -hex 32)

py() {  # py <database> <command...>
  local db="$1"; shift
  docker run --rm --network "$NET" --user "$(id -u):$(id -g)" -v "$RP:/rp" \
    -e POSTGRES_USER="$PGUSER_" -e POSTGRES_PASSWORD="$PW" -e POSTGRES_DB="$db" -e DB_HOST="$C" \
    -e JWT_ACCESS_SECRET="$JA" -e JWT_SIGNUP_SECRET="$JS" -e KAKAO_NATIVE_APP_KEY=test \
    -e GOOGLE_WEB_CLIENT_ID=test.apps.googleusercontent.com "$IMAGE" "$@"
}
die() { echo "STOP: $*"; exit 1; }

echo "=== databases"
docker exec "$C" sh -c 'for d in rp_live rp_restored; do dropdb -U "$POSTGRES_USER" --if-exists $d; done; createdb -U "$POSTGRES_USER" rp_live' || die "createdb"
py rp_live alembic upgrade head 2>&1 | tail -1; [ "${PIPESTATUS[0]}" -eq 0 ] || die "alembic"

echo "=== setup (before the backup)"
py rp_live python -m scripts.check_repurge_phases setup 2>&1 | grep -v '^Traceback\|^  \|Error: injected'; [ "${PIPESTATUS[0]}" -eq 0 ] || die "setup"

echo "=== backup with the snapshot check"
name="daily-$(date -u +%Y%m%dT%H%M%SZ).dump"
echo "$name" > "$RP/backup_name"
docker exec -i -e DELTA_SECONDS=300 -e POSTGRES_DB=rp_live "$C" bash -s < "$HERE/backup_snapshot.sh" > "$RP/$name" || die "backup"
echo "$name $(stat -c %s "$RP/$name") bytes"

echo "=== withdraw (after the backup)"
py rp_live python -m scripts.check_repurge_phases withdraw 2>&1 | grep -v '^Traceback\|^  \|Error: injected'; [ "${PIPESTATUS[0]}" -eq 0 ] || die "withdraw"

echo "=== restore into rp_restored"
docker exec "$C" sh -c 'createdb -U "$POSTGRES_USER" rp_restored' || die "createdb rp_restored"
docker exec -i "$C" sh -c 'pg_restore -U "$POSTGRES_USER" -d rp_restored --no-owner' < "$RP/$name" || die "pg_restore"

echo "=== verify (re-purge on the restored database)"
py rp_restored python -m scripts.check_repurge_phases verify 2>&1 | grep -v '^Traceback\|^  \|Error: injected'
rc=${PIPESTATUS[0]}
echo "files: $RP"
exit "$rc"
