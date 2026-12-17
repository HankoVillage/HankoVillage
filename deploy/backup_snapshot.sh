#!/usr/bin/env bash
# Backup snapshot check + dump (paper A, design document 5.4 step 6). Runs INSIDE the db container:
#
#   docker compose exec -T -e DELTA_SECONDS=300 db bash -s < deploy/backup_snapshot.sh > file.dump
#
# One psql session stays open in a REPEATABLE READ transaction and exports its snapshot. In that
# same snapshot it counts withdrawal attempts still pending DELTA_SECONDS after requested_at.
#   0      -> pg_dump --snapshot=<that snapshot> writes the dump to stdout, exit 0
#   1 or more -> no dump, exit 3 (backup.sh throws the attempt away and retries later)
#   error  -> exit 1
# Why: a withdrawal that commits after the backup is pending in the backup's snapshot. If no
# pending attempt is older than DELTA, every such attempt (and its intent record) was created after
# (backup time - DELTA), so the record outlives the backup's use (record retention 17 days).
# Messages go to stderr; stdout carries only the dump.

set -uo pipefail
DELTA_SECONDS="${DELTA_SECONDS:?DELTA_SECONDS is required}"
[[ "$DELTA_SECONDS" =~ ^[0-9]+$ ]] || { echo "snapshot: DELTA_SECONDS must be a number" >&2; exit 1; }
DB=(-U "$POSTGRES_USER" -d "$POSTGRES_DB")

coproc PSQL { psql "${DB[@]}" -AtqX -v ON_ERROR_STOP=1 2>&1; }

send() { printf '%s\n' "$1" >&"${PSQL[1]}"; }
# Reads one line into REPLY_LINE. No command substitution: coproc descriptors are not visible in subshells.
recv() { IFS= read -r -t 30 REPLY_LINE <&"${PSQL[0]}"; }
finish() {
  local pid="$PSQL_PID" fd="${PSQL[1]}"
  send "$1"
  eval "exec ${fd}>&-"   # EOF ends psql after the last statement
  wait "$pid" 2>/dev/null
}

send "BEGIN ISOLATION LEVEL REPEATABLE READ;"
send "SELECT pg_export_snapshot();"
if ! recv || ! [[ "$REPLY_LINE" =~ ^[0-9A-F]+-[0-9A-F]+-[0-9]+$ ]]; then
  echo "snapshot: could not export a snapshot: ${REPLY_LINE:-no answer}" >&2
  finish "ROLLBACK;"
  exit 1
fi
snapshot="$REPLY_LINE"

send "SELECT count(*) FROM withdrawal_attempts WHERE status = 'pending' AND requested_at < clock_timestamp() - make_interval(secs => $DELTA_SECONDS);"
if ! recv || ! [[ "$REPLY_LINE" =~ ^[0-9]+$ ]]; then
  echo "snapshot: check query failed: ${REPLY_LINE:-no answer}" >&2
  finish "ROLLBACK;"
  exit 1
fi
old_pending="$REPLY_LINE"

if [ "$old_pending" -ne 0 ]; then
  echo "snapshot: rejected, $old_pending pending attempt(s) older than ${DELTA_SECONDS}s in this snapshot" >&2
  finish "ROLLBACK;"
  exit 3
fi

# The exporting transaction stays open (idle) while pg_dump uses its snapshot.
pg_dump "${DB[@]}" -Fc --snapshot="$snapshot"
rc=$?
finish "COMMIT;"
[ "$rc" -eq 0 ] && echo "snapshot: ok, 0 pending attempts older than ${DELTA_SECONDS}s" >&2
exit "$rc"
