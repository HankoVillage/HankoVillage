#!/usr/bin/env bash
# Paper A: reproduce the shortest counterexamples (table 2) on the real system, P vs each variant.
# THROWAWAY container only: it creates and drops the databases vr_base, vr_live, vr_r1, vr_r2.
#
#   CONTAINER=pgtt-db IMAGE=pgtt-api NETWORK=pgtt-net deploy/check_variants.sh [CASE ...]
#
# Each case runs twice (P, then the variant) on fresh databases and a fresh folder.
# Python side: backend/scripts/check_variants_phases.py (its docstring lists what is emulated).
set -uo pipefail
C="${CONTAINER:-pgtt-db}"; IMAGE="${IMAGE:-pgtt-api}"; NET="${NETWORK:-pgtt-net}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TOP="$PWD/variants-check-$(date -u +%Y%m%dT%H%M%SZ)"
CASES=("${@:-M1 M2 M3 M4 M5 M6 M9 M10 M12}")
read -r -a CASES <<< "${CASES[*]}"
PGUSER_=$(docker exec "$C" printenv POSTGRES_USER)
PW=$(docker exec "$C" printenv POSTGRES_PASSWORD)
JA=$(openssl rand -hex 32); JS=$(openssl rand -hex 32)
mkdir -p "$TOP"

py() {  # py <database> <args...>
  local db="$1"; shift
  docker run --rm --network "$NET" --user "$(id -u):$(id -g)" -v "$RP:/rp" \
    -e POSTGRES_USER="$PGUSER_" -e POSTGRES_PASSWORD="$PW" -e POSTGRES_DB="$db" -e DB_HOST="$C" \
    -e JWT_ACCESS_SECRET="$JA" -e JWT_SIGNUP_SECRET="$JS" -e KAKAO_NATIVE_APP_KEY=test \
    -e GOOGLE_WEB_CLIENT_ID=test.apps.googleusercontent.com "$IMAGE" "$@" 2>&1
}
# Only the result lines (the injected failures also print tracebacks and error logs).
phase() { py "$1" python -u -m scripts.check_variants_phases "$CASE" "$MODE" "$2" | grep -E '^(PASS|FAIL|start |after |verify )'; }
sql() { docker exec "$C" sh -c "$1"; }
die() { echo "STOP: $*"; exit 1; }

backup() {  # backup <database> <delta> [name]  -> dump with the snapshot check; returns its exit code
  local name="${3:-daily-$(date -u +%Y%m%dT%H%M%SZ).dump}"
  docker exec -i -e DELTA_SECONDS="$2" -e POSTGRES_DB="$1" "$C" bash -s < "$HERE/backup_snapshot.sh" > "$RP/$name"
  local rc=$?
  if [ "$rc" -eq 0 ]; then echo "$name" > "$RP/backup_name"; echo "  backup $name ($(stat -c %s "$RP/$name") bytes, snapshot check passed)";
  else rm -f "$RP/$name"; echo "  backup REFUSED by the snapshot check (exit $rc)"; fi
  return "$rc"
}
rawdump() {  # M12 variant: plain pg_dump, no snapshot check
  local name="daily-$(date -u +%Y%m%dT%H%M%SZ).dump"
  docker exec -e POSTGRES_DB="$1" "$C" sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$RP/$name" || die "pg_dump"
  echo "$name" > "$RP/backup_name"; echo "  backup $name (plain pg_dump, no snapshot check)"
}
restore() {  # restore <new database>
  sql "dropdb -U \"\$POSTGRES_USER\" --if-exists $1 && createdb -U \"\$POSTGRES_USER\" $1" || die "createdb $1"
  docker exec -i "$C" sh -c "pg_restore -U \"\$POSTGRES_USER\" -d $1 --no-owner" < "$RP/$(cat "$RP/backup_name")" || die "pg_restore"
  echo "  restored $(cat "$RP/backup_name") into $1"
}
held_start() {  # start the withdrawal whose T2 COMMIT waits; return when it is waiting
  phase vr_live start & HELD=$!
  for _ in $(seq 300); do [ -e "$RP/ready" ] && return 0; sleep 0.2; done
  die "the held T2 never got ready"
}
release() { touch "$RP/go"; wait "$HELD"; }

echo "=== base database (migrations once)"
sql 'for d in vr_live vr_r1 vr_r2 vr_base; do dropdb -U "$POSTGRES_USER" --if-exists $d; done; createdb -U "$POSTGRES_USER" vr_base' || die "createdb"
RP="$TOP"; py vr_base alembic upgrade head | tail -1

fails=0
for CASE in "${CASES[@]}"; do
  for MODE in P V; do
    RP="$TOP/$CASE-$MODE"; mkdir -p "$RP/records" "$RP/photos"
    echo "=== $CASE $([ $MODE = P ] && echo P || echo variant)"
    sql 'for d in vr_live vr_r1 vr_r2; do dropdb -U "$POSTGRES_USER" --if-exists $d; done; createdb -U "$POSTGRES_USER" -T vr_base vr_live' || die "createdb"
    case "$CASE" in
      M6)
        backup vr_live 300 || die "backup S1"
        phase vr_live start
        restore vr_r1
        phase vr_r1 verify
        phase vr_r1 after                                   # B signs up in the restored database
        sleep 1; backup vr_r1 300 || die "backup S2"
        restore vr_r2
        out=$(phase vr_r2 verify); echo "$out" ;;
      M9)
        phase vr_live start
        backup vr_live 300 || die "backup"
        restore vr_r1
        out=$(phase vr_r1 verify); echo "$out" ;;
      M12)
        held_start
        sleep 3                                             # the attempt is now pending longer than DELTA (2 s)
        if [ "$MODE" = P ]; then
          backup vr_live 2 && die "the snapshot check should have refused"
          release; phase vr_live after
          backup vr_live 2 || die "second backup"
        else
          rawdump vr_live
          release; phase vr_live after
        fi
        restore vr_r1
        out=$(phase vr_r1 verify); echo "$out" ;;
      *)
        held_start
        if [ "$CASE" = M10 ]; then
          backup vr_live 300 "daily-$(date -u -d '-17 days' +%Y%m%dT%H%M%SZ).dump" || die "backup"
        else
          backup vr_live 300 || die "backup"
        fi
        release
        [[ "$CASE" =~ ^(M2|M3|M10)$ ]] && phase vr_live after
        restore vr_r1
        out=$(phase vr_r1 verify); echo "$out" ;;
    esac
    grep -q '^PASS' <<< "$out" || fails=$((fails + 1))
  done
done
total=$(( ${#CASES[@]} * 2 ))
echo "=== $((total - fails))/$total as expected (P holds, variant violates)"
echo "files: $TOP"
exit $(( fails > 0 ))
