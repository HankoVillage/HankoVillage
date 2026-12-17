"""Paper A, step 2: check the withdrawal record format against a REAL PostgreSQL.

Throwaway test databases only. Everything runs in one transaction that is rolled back,
and records go to a temporary local folder (no OCI bucket).

  python -m scripts.check_withdrawal_records

What it checks:
  1. created_at survives write -> read of an intent record exactly: the restored value finds the
     same member with  id = :id AND created_at = :ts  (several values, several session time zones),
     and a value 1 microsecond off finds nobody (the comparison is exact, not rounded).
  2. A cancel record is written once; a second call does not rewrite it.
  3. Listing returns intent and cancel ids and ignores other object names.
  4. Naive datetimes and unknown record versions are refused.
Exit code 0 only if every check passed.
"""
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.db import engine
from app.storage import LocalStorage
from app.withdrawal_records import (
    IntentRecord,
    cancel_key,
    decode_intent,
    encode_intent,
    intent_key,
    list_records,
    read_intent,
    write_cancel_if_absent,
    write_intent,
)

SESSION_TIME_ZONES = ["UTC", "Asia/Seoul", "America/St_Johns", "Asia/Kathmandu"]
# SQL literals for users.created_at: microseconds, none, 1 microsecond, other offsets, the DB clock.
CREATED_AT_SQL = [
    "'2026-12-17 21:30:00.123456+09'",
    "'2026-01-01 00:00:00+00'",
    "'2026-03-08 02:30:00.000001-05'",
    "'2026-07-01 12:00:00.999999+05:45'",
    "clock_timestamp()",
]

results: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def main() -> int:
    storage = LocalStorage(tempfile.mkdtemp(prefix="records-"))
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            n = 0
            for tz in SESSION_TIME_ZONES:
                conn.execute(text(f"SET LOCAL TIME ZONE '{tz}'"))
                for literal in CREATED_AT_SQL:
                    n += 1
                    user_id, created_at = conn.execute(
                        text(
                            "INSERT INTO users (nickname, provider, provider_id, terms_agreed_at, created_at) "
                            f"VALUES (:nick, 'test', :pid, now(), {literal}) RETURNING id, created_at"
                        ),
                        {"nick": f"rt{n}", "pid": f"roundtrip-{n}"},
                    ).one()
                    attempt_id = uuid.uuid4()
                    write_intent(storage, attempt_id, user_id, created_at, datetime.now(timezone.utc), [None, "a/b.jpg"])
                    rec = read_intent(storage, attempt_id)
                    found = conn.execute(
                        text("SELECT id FROM users WHERE id = :id AND created_at = :ts"),
                        {"id": rec.user_id, "ts": rec.created_at},
                    ).scalars().all()
                    off = conn.execute(
                        text("SELECT id FROM users WHERE id = :id AND created_at = :ts"),
                        {"id": rec.user_id, "ts": rec.created_at + timedelta(microseconds=1)},
                    ).scalars().all()
                    check(
                        found == [user_id] and off == [] and rec.photo_keys == ("a/b.jpg",),
                        f"1 roundtrip tz={tz} created_at={literal} db={created_at.isoformat()} "
                        f"record={rec.created_at.isoformat()} match={found} off_by_1us={off}",
                    )
        finally:
            trans.rollback()  # leave nothing behind in the test database

    attempt_id = uuid.uuid4()
    write_intent(storage, attempt_id, 1, datetime.now(timezone.utc), datetime.now(timezone.utc), [])
    first = write_cancel_if_absent(storage, attempt_id)
    before = storage.get(cancel_key(attempt_id))
    second = write_cancel_if_absent(storage, attempt_id)
    check(first is True and second is False and storage.get(cancel_key(attempt_id)) == before,
          f"2 cancel written once: first={first} second={second}")

    storage.put("withdrawals/not-a-uuid.json", b"{}", "application/json")
    storage.put("withdrawals/readme.txt", b"", "text/plain")
    other = uuid.uuid4()
    write_intent(storage, other, 2, datetime.now(timezone.utc), datetime.now(timezone.utc), [])
    listing = list_records(storage)
    check(attempt_id in listing.intents and other in listing.intents and listing.cancels == frozenset({attempt_id})
          and len(listing.intents) == n + 2,
          f"3 listing: intents={len(listing.intents)} (expected {n + 2}) cancels={len(listing.cancels)} (expected 1)")
    check(type(listing).from_json(listing.to_json()) == listing, "3 listing survives save -> load")
    check(intent_key(attempt_id) == f"withdrawals/{attempt_id}.json", f"3 name rule: {intent_key(attempt_id)}")

    try:
        write_intent(storage, uuid.uuid4(), 3, datetime(2026, 1, 1), datetime.now(timezone.utc), [])
        check(False, "4 naive datetime refused")
    except ValueError:
        check(True, "4 naive datetime refused")
    bad = encode_intent(IntentRecord(uuid.uuid4(), 4, datetime.now(timezone.utc), datetime.now(timezone.utc), ()))
    try:
        decode_intent(bad.replace(b'"v":2', b'"v":1'))
        check(False, "4 unknown version refused")
    except ValueError:
        check(True, "4 unknown version refused")

    failed = [label for ok, label in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
