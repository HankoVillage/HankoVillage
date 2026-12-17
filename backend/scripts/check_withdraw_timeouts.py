"""Paper A, step 9: the time budget of the withdrawal (design section 7), measured.

Run inside the api container of the TEST environment (~/hankovillage-sua):

  docker compose exec -T api python -m scripts.check_withdraw_timeouts

Budget: before the record 1 s (7 statements), records bucket connect 1 s + read 2 s without
retries, T2 3 s (7 statements, lock_timeout below statement_timeout). Target for the answer: 8 s.

  W1  normal withdrawal with the real records bucket: time of each part
  W2  another session holds the member row: T2 stops by lock_timeout; the cancel then cancels
  W3  another session locks the attempts table: T1 stops by statement_timeout; nothing committed
  W4  the records endpoint accepts but never answers: stops after the read timeout, ONE connection
  W5  the records endpoint cannot be reached: stops after the connect timeout
Exit code 0 only if every check passed.
"""
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, text

import app.withdrawal as withdrawal
from app.config import settings
from app.db import SessionLocal
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.storage import get_records_storage
from app.withdrawal import WithdrawalFailed, cancel_attempt, withdraw_account

if settings.storage_backend != "oci" or not settings.oci_records_bucket.startswith("hanko-test-"):
    sys.exit("STOP: needs STORAGE_BACKEND=oci and a hanko-test-* records bucket")

records = get_records_storage()
oci = records._oci
results: list[tuple[bool, str]] = []
members: list[int] = []
TARGET = 8.0
before_ms = settings.withdrawal_before_record_budget_ms // withdrawal.STATEMENTS_BEFORE_RECORD
t2_ms = settings.withdrawal_t2_budget_ms // withdrawal.STATEMENTS_T2
print(f"limits: before the record {before_ms} ms/statement, T2 {t2_ms} ms/statement, "
      f"lock_timeout {t2_ms * 3 // 4} ms, records connect {settings.oci_records_connect_timeout_seconds} s "
      f"read {settings.oci_records_read_timeout_seconds} s, no retries")


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def make_member() -> int:
    with SessionLocal() as db:
        user = User(nickname=f"t{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=f"time-{uuid.uuid4().hex}",
                    profile_image_key=f"profile/t-{uuid.uuid4().hex}.jpg", terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="yarn", label_image_key=f"yarn/t-{uuid.uuid4().hex}.jpg"))
        db.commit()
        members.append(user.id)
        return user.id


def run(uid: int, recs) -> tuple[float, str, uuid.UUID | None]:
    t = time.monotonic()
    with SessionLocal() as db:
        try:
            done = withdraw_account(db, uid, recs)
            return time.monotonic() - t, "ok", done.attempt_id
        except WithdrawalFailed as exc:
            return time.monotonic() - t, exc.step, exc.attempt_id


def status_of(aid) -> str | None:
    with SessionLocal() as db:
        att = db.get(WithdrawalAttempt, aid) if aid else None
        return att.status if att else None


def member_exists(uid: int) -> bool:
    with SessionLocal() as db:
        return db.get(User, uid) is not None


# W1: normal, with timing of each part.
parts: dict[str, float] = {}
real_write_intent = withdrawal.write_intent
def timed_write_intent(*args, **kwargs):
    t = time.monotonic()
    try:
        return real_write_intent(*args, **kwargs)
    finally:
        parts["record"] = time.monotonic() - t
withdrawal.write_intent = timed_write_intent
uid = make_member()
elapsed, step, aid = run(uid, records)
withdrawal.write_intent = real_write_intent
check(step == "ok" and not member_exists(uid) and status_of(aid) == "done" and elapsed < TARGET,
      f"W1 normal: {step} in {elapsed:.3f} s (records bucket {parts.get('record', 0):.3f} s, "
      f"database {elapsed - parts.get('record', 0):.3f} s), {status_of(aid)}")

# W2: the member row is held by another session during T2.
uid = make_member()
holder = SessionLocal()
holder.execute(text("SELECT id FROM users WHERE id = :id FOR UPDATE"), {"id": uid})
elapsed, step, aid = run(uid, records)
holder.rollback()
holder.close()
after = cancel_attempt(aid, records) if aid else None
check(step == "t2" and member_exists(uid) and after == "cancelled" and elapsed < TARGET,
      f"W2 member row held: stopped at {step} in {elapsed:.3f} s (lock_timeout {t2_ms * 3 // 4} ms), "
      f"member kept, cancel afterwards: {after}")

# W3: the attempts table is locked by another session: T1's INSERT waits, statement_timeout stops it.
uid = make_member()
holder = SessionLocal()
holder.execute(text("LOCK TABLE withdrawal_attempts IN ACCESS EXCLUSIVE MODE"))
elapsed, step, aid = run(uid, records)
holder.rollback()
holder.close()
after = cancel_attempt(aid, records) if aid else None
check(step == "t1" and member_exists(uid) and status_of(aid) is None and after == "not_pending"
      and elapsed < TARGET,
      f"W3 attempts table locked: stopped at {step} in {elapsed:.3f} s (statement_timeout {before_ms} ms), "
      f"no attempt row, cancel afterwards: {after}")


# W4 and W5: the same storage object, its client pointed elsewhere (same timeouts, same signer).
def pointed_at(endpoint: str):
    client = oci.object_storage.ObjectStorageClient(
        config={"region": settings.oci_region}, signer=records.client.base_client.signer,
        service_endpoint=endpoint, **records.client_kwargs)
    clone = type(records).__new__(type(records))
    clone.__dict__.update(records.__dict__)
    clone.client = client
    return clone

connections = []
listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen()
port = listener.getsockname()[1]
def accept_and_stay_silent():
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        connections.append(conn)  # never answers
threading.Thread(target=accept_and_stay_silent, daemon=True).start()

uid = make_member()
elapsed, step, aid = run(uid, pointed_at(f"http://127.0.0.1:{port}"))
after = cancel_attempt(aid, records) if aid else None
read_s = settings.oci_records_read_timeout_seconds
check(step == "record" and len(connections) == 1 and read_s <= elapsed < read_s + 1.5 and member_exists(uid)
      and after == "cancelled",
      f"W4 records endpoint silent: stopped at {step} in {elapsed:.3f} s (read timeout {read_s} s), "
      f"connections={len(connections)}, cancel afterwards: {after}")
listener.close()

uid = make_member()
elapsed, step, aid = run(uid, pointed_at("http://10.255.255.1:81"))
after = cancel_attempt(aid, records) if aid else None
conn_s = settings.oci_records_connect_timeout_seconds
check(step == "record" and elapsed < conn_s + 1.5 and member_exists(uid) and after == "cancelled",
      f"W5 records endpoint unreachable: stopped at {step} in {elapsed:.3f} s (connect timeout {conn_s} s), "
      f"cancel afterwards: {after}")

# Remove the test members that are still there.
with SessionLocal() as db:
    for uid in members:
        user = db.get(User, uid)
        if user:
            db.delete(user)
    db.commit()

failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
