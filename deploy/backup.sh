#!/usr/bin/env bash
# Daily DB backup and expired refresh token cleanup.
# systemd runs it every day at 04:00 KST (deploy/systemd/hanko-backup.timer).
# Run it by hand from the project folder with:  deploy/backup.sh
#
# 0. withdrawal cleanup (paper A), then 1. snapshot check + pg_dump into ~/backups (owner-only file);
#    a snapshot with a withdrawal pending longer than DELTA is thrown away and retried (up to ~1 hour)
# 2. check the file (not empty, pg_restore can read its table of contents)
# 3. upload it to the hanko-backup bucket and verify size and MD5 (the server can only create and list there)
# 4. keep the 3 newest daily backups on the server
# 5. delete refresh tokens that expired more than 30 days ago (runs even if the backup failed)
# 6. log one line per step to ~/backups/backup.log; email an alert if any step failed
# The log and the alert hold no personal data.

set -uo pipefail
umask 077

PROJECT_DIR="${PROJECT_DIR:-$HOME/hankovillage}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
LOG="$BACKUP_DIR/backup.log"
KEEP_LOCAL_COPIES=3

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
cd "$PROJECT_DIR" || { echo "$(date -u +%FT%TZ) start FAILED: no project folder" >> "$LOG"; exit 1; }

log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }
failed=""

# After a reboot (Persistent=true catches up a missed run) the containers may still be starting.
for _ in $(seq 1 30); do
  docker compose exec -T db pg_isready -q >/dev/null 2>&1 && break
  sleep 2
done

# Paper A: withdrawal cleanup first, then the backup snapshot check (deploy/backup_snapshot.sh).
# A snapshot holding a withdrawal attempt pending longer than DELTA is thrown away; retry every
# RETRY_WAIT seconds, give up (alert, keep yesterday's backups) after MAX_TRIES tries (about 1 hour).
RETRY_WAIT="${RETRY_WAIT:-300}"
MAX_TRIES="${MAX_TRIES:-12}"
# DELTA comes from the api settings, so the check and the cleanup always use the same value.
delta=$(docker compose exec -T api python -c "from app.config import settings; print(settings.withdrawal_delta_seconds)" 2>/dev/null | tr -d '[:space:]')
if ! [[ "$delta" =~ ^[0-9]+$ ]]; then
  log "dump FAILED: could not read WITHDRAWAL_DELTA_SECONDS from the api container"
  failed="$failed dump"
fi

try=0
while [ -z "$failed" ]; do
  try=$((try + 1))
  if result=$(docker compose exec -T api python -m scripts.withdrawal_cleanup 2>&1); then
    log "${result##*$'\n'}"
  else
    # The snapshot check below still protects the backup; the cleanup runs again on the next try.
    log "withdrawal cleanup FAILED (try $try)"
  fi
  # The name is fixed before the dump, so the backup age read from it is never too small.
  name="daily-$(date -u +%Y%m%dT%H%M%SZ).dump"
  file="$BACKUP_DIR/$name"
  # 1, 2. snapshot check + dump, and check the file
  docker compose exec -T -e DELTA_SECONDS="$delta" db bash -s < deploy/backup_snapshot.sh > "$file" 2>> "$LOG"
  rc=$?
  if [ "$rc" -eq 0 ] && [ -s "$file" ] && docker compose exec -T db pg_restore --list < "$file" > /dev/null; then
    log "dump ok: $name $(stat -c %s "$file") bytes (try $try)"
    break
  fi
  rm -f "$file"
  if [ "$rc" -ne 3 ]; then
    log "dump FAILED (exit $rc)"
    failed="$failed dump"
  elif [ "$try" -ge "$MAX_TRIES" ]; then
    log "dump REJECTED $try times: a withdrawal attempt stayed pending; no backup today"
    failed="$failed dump-rejected"
  else
    log "dump rejected (try $try): withdrawal attempt pending longer than ${delta}s; retry in ${RETRY_WAIT}s"
    sleep "$RETRY_WAIT"
  fi
done

# 3. upload (only when the dump is good)
if [ -z "$failed" ]; then
  if result=$(docker compose exec -T api python -m scripts.backup_upload "db/$name" < "$file" 2>&1); then
    log "$result"
  else
    log "upload FAILED: ${result:-no output}"
    failed="$failed upload"
  fi
fi

# 4. keep the newest daily copies on the server (manual before-*.dump files are not touched).
#    Skipped when this run failed, so local copies are not lost while uploads are broken.
if [ -z "$failed" ]; then
  ls -1t "$BACKUP_DIR"/daily-*.dump 2>/dev/null | tail -n +$((KEEP_LOCAL_COPIES + 1)) | while read -r old; do
    rm -f "$old" && log "local copy removed: $(basename "$old")"
  done
fi

# 5. expired refresh tokens: a token past expires_at is refused anyway; 30 days keeps room to investigate
if deleted=$(docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAq -v ON_ERROR_STOP=1' <<'SQL'
WITH d AS (DELETE FROM refresh_tokens WHERE expires_at < now() - interval '30 days' RETURNING 1)
SELECT count(*) FROM d;
SQL
); then
  log "token cleanup ok: ${deleted} rows"
else
  log "token cleanup FAILED"
  failed="$failed token-cleanup"
fi

# 6. alert
if [ -n "$failed" ]; then
  alert=$(docker compose exec -T api python -m scripts.backup_alert $failed 2>&1) || true
  log "${alert:-alert: no output}"
  log "done with failures:$failed"
  exit 1
fi
log "done"
