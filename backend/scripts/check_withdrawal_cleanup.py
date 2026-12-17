"""Paper A, step 4: run the withdrawal cleanup against a REAL PostgreSQL.

Throwaway test databases only. Attempt rows are inserted with requested_at in the past
(database clock); records and photos go to temporary local folders (no OCI bucket).

  python -m scripts.check_withdrawal_cleanup

Checks (only the rows this script inserts; rows from earlier tests may also be handled):
  1  pending older than DELTA      -> cancelled + cancel record
  2  pending younger than DELTA    -> untouched
  3  pending older than DELTA whose row is locked by an uncommitted "T2" (conditional update done,
     COMMIT pending): skipped without waiting; after that COMMIT it stays done, no cancel record
  4  cancelled without cancel record -> record written; cancelled with record -> nothing
  5  done, photos not deleted, intent record present -> photos deleted, photos_deleted_at set
  6  done, photos not deleted, 16 days old, intent missing -> reported (intent_missing, overdue)
  7  18 days old -> row deleted; the 16-day row is kept
  8  a second run changes nothing
Exit code 0 only if every check passed.
"""
import sys
import tempfile
import time
import uuid

from sqlalchemy import text

from app.db import SessionLocal, engine
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.photos import thumb_key
from app.storage import LocalStorage
from app.withdrawal_records import cancel_key, write_cancel_if_absent, write_intent
from scripts.withdrawal_cleanup import run

DELTA = 300
PHOTO_REPORT = 15 * 24 * 3600
RETENTION = 17 * 24 * 3600

records = LocalStorage(tempfile.mkdtemp(prefix="records-"))
photos = LocalStorage(tempfile.mkdtemp(prefix="photos-"))
results: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def insert(status: str, age: str, photos_done: bool = False) -> uuid.UUID:
    attempt_id = uuid.uuid4()
    with SessionLocal() as db:
        db.execute(
            text(
                "INSERT INTO withdrawal_attempts (attempt_id, status, requested_at, photos_deleted_at) "
                f"VALUES (:id, :status, clock_timestamp() - interval '{age}', "
                + ("clock_timestamp()" if photos_done else "NULL") + ")"
            ),
            {"id": attempt_id, "status": status},
        )
        db.commit()
    return attempt_id


def row(attempt_id: uuid.UUID):
    with SessionLocal() as db:
        a = db.get(WithdrawalAttempt, attempt_id)
        return None if a is None else (a.status, a.photos_deleted_at is not None)


def has_cancel(attempt_id: uuid.UUID) -> bool:
    return records.exists(cancel_key(attempt_id))


def intent(attempt_id: uuid.UUID, keys: list[str]) -> None:
    with SessionLocal() as db:
        requested_at = db.get(WithdrawalAttempt, attempt_id).requested_at
    write_intent(records, attempt_id, 1, requested_at, requested_at, keys)


old_pending = insert("pending", "10 minutes")
young_pending = insert("pending", "1 minute")
locked_pending = insert("pending", "10 minutes")
cancelled_bare = insert("cancelled", "1 hour")
cancelled_with = insert("cancelled", "1 hour")
write_cancel_if_absent(records, cancelled_with)
done_photos = insert("done", "1 hour")
keys = [f"yarn/c-{uuid.uuid4().hex}.jpg", f"pattern/c-{uuid.uuid4().hex}.jpg"]
for k in keys:
    photos.put(k, b"x", "image/jpeg")
    photos.put(thumb_key(k), b"x", "image/jpeg")
intent(done_photos, keys)
overdue = insert("done", "16 days")
expired = insert("done", "18 days", photos_done=True)

# "T2" of locked_pending: conditional update done, COMMIT not yet (holds the row lock).
t2 = engine.connect()
t2_tx = t2.begin()
t2.execute(
    text("UPDATE withdrawal_attempts SET status = 'done' WHERE attempt_id = :id AND status = 'pending'"),
    {"id": locked_pending},
)

started = time.monotonic()
first = run(records, photos, DELTA, PHOTO_REPORT, RETENTION)
elapsed = time.monotonic() - started
check(locked_pending in first.skipped_locked and elapsed < 5,
      f"3 locked row skipped without waiting: skipped={locked_pending in first.skipped_locked} elapsed={elapsed:.2f}s")
t2_tx.commit()
t2.close()

check(row(old_pending) == ("cancelled", False) and has_cancel(old_pending),
      f"1 old pending -> {row(old_pending)} cancel_record={has_cancel(old_pending)}")
check(row(young_pending) == ("pending", False) and not has_cancel(young_pending),
      f"2 young pending -> {row(young_pending)} cancel_record={has_cancel(young_pending)}")
check(row(locked_pending) == ("done", False) and not has_cancel(locked_pending),
      f"3 after T2 COMMIT -> {row(locked_pending)} cancel_record={has_cancel(locked_pending)}")
check(has_cancel(cancelled_bare) and cancelled_bare in first.cancel_records_written
      and cancelled_with not in first.cancel_records_written,
      f"4 cancel records: bare written={cancelled_bare in first.cancel_records_written} existing rewritten={cancelled_with in first.cancel_records_written}")
left = sum(photos.exists(k) + photos.exists(thumb_key(k)) for k in keys)
check(row(done_photos) == ("done", True) and left == 0 and done_photos in first.photos_deleted,
      f"5 photo retry -> {row(done_photos)} files_left={left}")
check(overdue in first.intent_missing and overdue in first.photos_overdue and row(overdue) == ("done", False),
      f"6 overdue reported: intent_missing={overdue in first.intent_missing} overdue={overdue in first.photos_overdue}")
check(row(expired) is None and row(overdue) is not None and first.rows_expired >= 1,
      f"7 expiry: 18-day row gone={row(expired) is None} 16-day row kept={row(overdue) is not None} rows_expired={first.rows_expired}")
print("first run  " + first.summary())

second = run(records, photos, DELTA, PHOTO_REPORT, RETENTION)
print("second run " + second.summary())
check(not second.cancelled and not second.cancel_records_written and not second.photos_deleted
      and second.rows_expired == 0 and row(young_pending) == ("pending", False),
      "8 second run changes nothing (reports may repeat)")

failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
