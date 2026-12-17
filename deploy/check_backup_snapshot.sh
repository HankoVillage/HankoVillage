#!/usr/bin/env bash
# Paper A, step 5: run deploy/backup_snapshot.sh against a THROWAWAY PostgreSQL container.
# Never point it at the production db: it cancels pending attempts and deletes a test member.
#
#   CONTAINER=pgtt-db deploy/check_backup_snapshot.sh
#
# Cases
#   1  no old pending attempt      -> dump (exit 0); restored into a new database it has the same rows
#   2  pending attempt 10 minutes  -> rejected (exit 3), no dump output
#   3  uncommitted "T2" deleting a member, attempt 10 minutes old -> rejected (W1 without a WAL stall)
#   4  the same, attempt 1 minute old -> dump; the dump still has the member and the attempt pending
#      (allowed by design: the attempt is younger than DELTA, so its record outlives this backup)
set -uo pipefail
C="${CONTAINER:-pgtt-db}"
OUT="${OUT:-$PWD/snapshot-check}"
SCRIPT="$(dirname "$0")/backup_snapshot.sh"
mkdir -p "$OUT"
pass=0; fail=0
check() { if [ "$1" = ok ]; then pass=$((pass + 1)); echo "PASS $2"; else fail=$((fail + 1)); echo "FAIL $2"; fi; }
sql() { docker exec -i "$C" sh -c 'psql -U "$POSTGRES_USER" -d "${1:-$POSTGRES_DB}" -AtqX -v ON_ERROR_STOP=1' _ "${2:-}" <<<"$1"; }
snap() { docker exec -i -e DELTA_SECONDS=300 "$C" bash -s < "$SCRIPT" > "$1" 2> "$1.err"; echo $?; }
restore() {  # restore dump $1 into a fresh database $2
  docker exec "$C" sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$1" && createdb -U "$POSTGRES_USER" "$1"' _ "$2" &&
  docker exec -i "$C" sh -c 'pg_restore -U "$POSTGRES_USER" -d "$1" --no-owner' _ "$2" < "$1"
}

# Start from no pending attempts (earlier tests left one): this is a throwaway database.
sql "UPDATE withdrawal_attempts SET status = 'cancelled' WHERE status = 'pending';" >/dev/null

# 1 normal
rc=$(snap "$OUT/1.dump")
users=$(sql "SELECT count(*) FROM users;")
restore "$OUT/1.dump" r1 2>/dev/null
r_users=$(sql "SELECT count(*) FROM users;" r1)
r_attempts=$(sql "SELECT count(*) FROM withdrawal_attempts;" r1)
o_attempts=$(sql "SELECT count(*) FROM withdrawal_attempts;")
[ "$rc" = 0 ] && [ -s "$OUT/1.dump" ] && [ "$users" = "$r_users" ] && [ "$o_attempts" = "$r_attempts" ] && r=ok || r=no
check $r "1 normal: exit=$rc bytes=$(stat -c %s "$OUT/1.dump") users=$users restored=$r_users attempts=$o_attempts restored=$r_attempts ($(cat "$OUT/1.dump.err"))"

# 2 old pending
a2=$(sql "INSERT INTO withdrawal_attempts (attempt_id, requested_at) VALUES (gen_random_uuid(), clock_timestamp() - interval '10 minutes') RETURNING attempt_id;")
rc=$(snap "$OUT/2.dump")
[ "$rc" = 3 ] && [ ! -s "$OUT/2.dump" ] && r=ok || r=no
check $r "2 old pending: exit=$rc bytes=$(stat -c %s "$OUT/2.dump") ($(cat "$OUT/2.dump.err"))"
sql "UPDATE withdrawal_attempts SET status = 'cancelled' WHERE attempt_id = '$a2';" >/dev/null

# 3 and 4: an uncommitted T2 (member deleted, attempt done, COMMIT not yet) while the backup runs
in_flight() {  # $1 = attempt age; sets UID_ and AID_. No subshell, so the main shell can `wait` for it.
  UID_=$(sql "INSERT INTO users (nickname, provider, provider_id, terms_agreed_at) VALUES ('s' || substr(md5(random()::text), 1, 8), 'test', gen_random_uuid()::text, now()) RETURNING id;")
  AID_=$(sql "INSERT INTO withdrawal_attempts (attempt_id, requested_at) VALUES (gen_random_uuid(), clock_timestamp() - interval '$1') RETURNING attempt_id;")
  docker exec -i "$C" sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qX -v ON_ERROR_STOP=1' > /dev/null 2>&1 <<SQL &
BEGIN;
DELETE FROM users WHERE id = $UID_;
UPDATE withdrawal_attempts SET status = 'done' WHERE attempt_id = '$AID_' AND status = 'pending';
SELECT pg_sleep(8);
COMMIT;
SQL
  sleep 2   # let the DELETE and UPDATE run; the transaction now waits in pg_sleep, uncommitted
}

in_flight "10 minutes"; u3=$UID_; a3=$AID_
rc=$(snap "$OUT/3.dump")
[ "$rc" = 3 ] && [ ! -s "$OUT/3.dump" ] && r=ok || r=no
check $r "3 in-flight T2, attempt 10 min: exit=$rc ($(cat "$OUT/3.dump.err"))"
wait
after3=$(sql "SELECT (SELECT count(*) FROM users WHERE id = $u3) || ' ' || (SELECT status FROM withdrawal_attempts WHERE attempt_id = '$a3');")
[ "$after3" = "0 done" ] && r=ok || r=no
check $r "3 after its COMMIT: member_rows attempt = $after3"

in_flight "1 minute"; u4=$UID_; a4=$AID_
rc=$(snap "$OUT/4.dump")
wait
restore "$OUT/4.dump" r4 2>/dev/null
in_dump=$(sql "SELECT (SELECT count(*) FROM users WHERE id = $u4) || ' ' || (SELECT status FROM withdrawal_attempts WHERE attempt_id = '$a4');" r4)
now_db=$(sql "SELECT (SELECT count(*) FROM users WHERE id = $u4) || ' ' || (SELECT status FROM withdrawal_attempts WHERE attempt_id = '$a4');")
[ "$rc" = 0 ] && [ "$in_dump" = "1 pending" ] && [ "$now_db" = "0 done" ] && r=ok || r=no
check $r "4 in-flight T2, attempt 1 min: exit=$rc dump has member_rows attempt = '$in_dump', live db = '$now_db'"

docker exec "$C" sh -c 'dropdb -U "$POSTGRES_USER" --if-exists r1; dropdb -U "$POSTGRES_USER" --if-exists r4'
echo
echo "$pass/$((pass + fail)) passed"
[ "$fail" -eq 0 ]
