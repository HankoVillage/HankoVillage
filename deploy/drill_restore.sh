#!/usr/bin/env bash
# Paper A: restore drill in the TEST environment only. It OVERWRITES the test database with a backup.
#
#   cd ~/hankovillage-sua && deploy/drill_restore.sh
#   DRILL_EXTRA=50 deploy/drill_restore.sh     # 50 more members withdraw after the backup
#
# 1 prepare members  2 real backup (deploy/backup.sh: cleanup, snapshot check, upload to hanko-test-backup)
# 3 a withdrawal after the backup  4 TIMED restore procedure: stop api, pg_restore, re-purge, start api
# 5 check (backend/scripts/drill_restore.py)
set -uo pipefail
PROJECT_DIR="$PWD"
[ "$(basename "$PROJECT_DIR")" = "hankovillage-sua" ] || { echo "STOP: run it in ~/hankovillage-sua (test environment only)"; exit 1; }
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups-sua}"
DRILL="$HOME/drill-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$DRILL"
die() { echo "STOP: $*"; exit 1; }
run() {  # a one-off api container (works while the api service is stopped)
  docker compose run --rm --no-deps -T --user "$(id -u):$(id -g)" -e DRILL_EXTRA="${DRILL_EXTRA:-0}" -v "$DRILL:/drill" api "$@"
}
ms() { date +%s%3N; }

echo "=== 1 prepare (before the backup)"
run python -m scripts.drill_restore prepare 2>&1 | grep -E '^(prepare|PASS|FAIL)' || die "prepare"

echo "=== 2 real backup"
before=$(ls "$BACKUP_DIR"/daily-*.dump 2>/dev/null | sort | tail -1)
PROJECT_DIR="$PROJECT_DIR" BACKUP_DIR="$BACKUP_DIR" deploy/backup.sh || die "backup.sh failed: tail $BACKUP_DIR/backup.log"
file=$(ls "$BACKUP_DIR"/daily-*.dump | sort | tail -1)
[ "$file" != "$before" ] || die "no new backup file"
name=$(basename "$file")
tail -4 "$BACKUP_DIR/backup.log" | sed 's/^/  log: /'

echo "=== 3 withdrawal after the backup"
sleep 1
run python -m scripts.drill_restore withdraw 2>&1 | grep -E '^withdraw' || die "withdraw"

echo "=== 4 restore procedure (timed)"
t0=$(ms)
docker compose stop api >/dev/null 2>&1 || die "stop api"; t1=$(ms)
docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner' < "$file" \
  || die "pg_restore"; t2=$(ms)
run python -m scripts.withdrawal_repurge --backup "$name" --state /drill/repurge-state.json > "$DRILL/repurge-report.json" 2> "$DRILL/repurge.log"
rc=$?; t3=$(ms)
[ "$rc" -eq 0 ] || { echo "  re-purge exit $rc (api stays STOPPED): see $DRILL"; exit 1; }
docker compose start api >/dev/null 2>&1 || die "start api"
for _ in $(seq 60); do docker compose exec -T api python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)" >/dev/null 2>&1 && break; sleep 1; done
t4=$(ms)
python3 - "$DRILL/repurge-report.json" <<'EOF'
import json, sys
text = open(sys.argv[1]).read()
r = json.loads(text[text.index("{"):])
print(f"  backup age {r['backup_age_hours']} h (limit {r['limit_hours']} h); members deleted {len(r['members_deleted'])}, "
      f"no matching member {len(r['no_matching_member'])}, unreadable {len(r['intent_unreadable'])}, "
      f"photos failed {len(r['photos_failed'])}, settled done {len(r['settled_done'])}, "
      f"settled cancelled {len(r['settled_cancelled'])}, cancel records written {len(r['cancel_records_written'])}, "
      f"anomalies {len(r['anomalies'])}")
EOF
echo "  times: stop api $((t1-t0)) ms, pg_restore $((t2-t1)) ms, re-purge $((t3-t2)) ms, start until healthy $((t4-t3)) ms, total $((t4-t0)) ms"

echo "=== 5 check"
run python -m scripts.drill_restore check 2>&1 | grep -E '^(PASS|FAIL|[0-9]+/[0-9]+)'
echo "files: $DRILL"
