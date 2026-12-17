"""Paper A, step 3: run the real withdrawal endpoint (protocol P) against a REAL PostgreSQL.

Throwaway test databases only: it creates members and deletes some of them.
Records and photos go to temporary local folders (no OCI bucket). Social re-authentication is
replaced by a stub; failures are injected by wrapping functions in this process only.

  python -m scripts.check_withdraw_flow

Cases (design document 5.2):
  A  normal withdrawal
  B  intent record write fails
  C  a photo is added after the record was written (T2 photo key recheck)
  D  T2 COMMIT fails before committing
  E  T2 COMMIT succeeds but raises (response lost): the conditional cancel must change 0 rows
     and write NO cancel record, so a restore still deletes the account (paper: M4/M5)
  F  the attempt is cancelled (as the cleanup script would) before T2: T2 must not delete
Exit code 0 only if every check passed.
"""
import asyncio
import sys
import tempfile
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update

import app.routers.auth as auth
import app.withdrawal as withdrawal
from app.db import SessionLocal
from app.models.pattern import Pattern
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.storage import LocalStorage
from app.withdrawal_records import cancel_key, intent_key, read_intent

records = LocalStorage(tempfile.mkdtemp(prefix="records-"))
photos = LocalStorage(tempfile.mkdtemp(prefix="photos-"))
auth.get_records_storage = lambda: records
auth.get_private_storage = lambda: photos
auth.VERIFIERS["kakao"] = lambda token, max_age: token  # stub: the token is the provider id

results: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def make_member(tag: str) -> tuple[int, str, list[str]]:
    pid = f"flow-{uuid.uuid4().hex}"
    keys = [f"profile/{tag}-{uuid.uuid4().hex}.jpg", f"yarn/{tag}-{uuid.uuid4().hex}.jpg", f"pattern/{tag}-{uuid.uuid4().hex}.jpg"]
    with SessionLocal() as db:
        user = User(nickname=f"f{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    profile_image_key=keys[0], terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="yarn", label_image_key=keys[1]))
        db.add(Pattern(user_id=user.id, title="pattern", tag="etc", finished_photo_key=keys[2]))
        db.commit()
        user_id = user.id
    for k in keys:
        photos.put(k, b"x", "image/jpeg")
        photos.put(thumb_key(k), b"x", "image/jpeg")
    return user_id, pid, keys


def call_withdraw(user_id: int, pid: str):
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        response = auth.withdraw(auth.WithdrawalRequest(token=pid), user=user, db=db)
        return response, db
    except Exception:
        db.close()
        raise


def run_background(response) -> None:
    if response.background is not None:
        asyncio.run(response.background())


def state(user_id: int, attempt_id: uuid.UUID | None) -> dict:
    with SessionLocal() as db:
        member = db.get(User, user_id) is not None
        yarns = len(db.scalars(select(Yarn.id).where(Yarn.user_id == user_id)).all())
        attempt = db.get(WithdrawalAttempt, attempt_id) if attempt_id else None
        return {
            "member": member,
            "yarn_rows": yarns,
            "attempt": attempt.status if attempt else None,
            "photos_deleted_at": bool(attempt and attempt.photos_deleted_at),
            "intent": attempt_id is not None and records.exists(intent_key(attempt_id)),
            "cancel": attempt_id is not None and records.exists(cancel_key(attempt_id)),
        }


def latest_attempt_since(before: set) -> uuid.UUID | None:
    with SessionLocal() as db:
        now = set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())
    new = now - before
    return new.pop() if len(new) == 1 else None


def all_attempts() -> set:
    with SessionLocal() as db:
        return set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())


def photos_left(keys: list[str]) -> int:
    return sum(photos.exists(k) + photos.exists(thumb_key(k)) for k in keys)


def run_case(name: str, expect_status: int, expect: dict, keys_expected_left: int, setup=None, teardown=None) -> None:
    user_id, pid, keys = make_member(name)
    before = all_attempts()
    if setup:
        setup(user_id)
    try:
        response, db = call_withdraw(user_id, pid)
    finally:
        if teardown:
            teardown()
    db.close()
    run_background(response)
    attempt_id = latest_attempt_since(before)
    got = state(user_id, attempt_id)
    left = photos_left(keys)
    ok = response.status_code == expect_status and all(got[k] == v for k, v in expect.items()) and left == keys_expected_left
    check(ok, f"{name} status={response.status_code} {got} photo_files_left={left}")
    if name.startswith("A") and attempt_id:
        rec = read_intent(records, attempt_id)
        check(rec is not None and rec.user_id == user_id and set(rec.photo_keys) == set(keys),
              f"A  intent record has member id and all 3 photo keys: {rec and sorted(rec.photo_keys) == sorted(keys)}")


# A: normal.
run_case("A normal", 204,
         {"member": False, "yarn_rows": 0, "attempt": "done", "photos_deleted_at": True, "intent": True, "cancel": False}, 0)

# B: intent record write fails.
real_put_new = records.put_new
def failing_put_new(key, data, content_type):
    if key.endswith(".json"):
        raise OSError("injected: records bucket unavailable")
    return real_put_new(key, data, content_type)
def b_setup(_):
    records.put_new = failing_put_new
def b_teardown():
    records.put_new = real_put_new
run_case("B record fails", 503,
         {"member": True, "yarn_rows": 1, "attempt": "cancelled", "intent": False, "cancel": True}, 6,
         b_setup, b_teardown)

# C: a photo is added after the record was written.
real_write_intent = withdrawal.write_intent
def c_setup(user_id):
    def write_then_add_photo(*args, **kwargs):
        key = real_write_intent(*args, **kwargs)
        with SessionLocal() as other:
            other.add(Yarn(user_id=user_id, name="late", label_image_key=f"yarn/late-{uuid.uuid4().hex}.jpg"))
            other.commit()
        return key
    withdrawal.write_intent = write_then_add_photo
def restore_write_intent():
    withdrawal.write_intent = real_write_intent
run_case("C photo added", 503,
         {"member": True, "yarn_rows": 2, "attempt": "cancelled", "intent": True, "cancel": True}, 6,
         c_setup, restore_write_intent)


# D and E: wrap COMMIT of T2 (the 2nd commit of the request session).
def patch_second_commit(mode: str):
    original_withdraw_account = withdrawal.withdraw_account
    def wrapped(db, user_id, recs):
        real_commit = db.commit
        calls = {"n": 0}
        def commit():
            calls["n"] += 1
            if calls["n"] == 2:
                if mode == "before":
                    raise RuntimeError("injected: commit failed before committing")
                real_commit()
                raise RuntimeError("injected: committed, but the answer was lost")
            return real_commit()
        db.commit = commit
        return original_withdraw_account(db, user_id, recs)
    auth.withdraw_account = wrapped
    return lambda: setattr(auth, "withdraw_account", original_withdraw_account)

restore = None
def d_setup(_):
    global restore
    restore = patch_second_commit("before")
run_case("D commit fails", 503,
         {"member": True, "yarn_rows": 1, "attempt": "cancelled", "intent": True, "cancel": True}, 6,
         d_setup, lambda: restore())

def e_setup(_):
    global restore
    restore = patch_second_commit("after")
run_case("E committed, answer lost", 503,
         {"member": False, "yarn_rows": 0, "attempt": "done", "photos_deleted_at": False, "intent": True, "cancel": False}, 6,
         e_setup, lambda: restore())


# F: the attempt is cancelled by someone else (cleanup) between the record and T2.
def f_setup(_):
    def write_then_cancel(storage, attempt_id, *args, **kwargs):
        key = real_write_intent(storage, attempt_id, *args, **kwargs)
        with SessionLocal() as other:
            other.execute(update(WithdrawalAttempt).where(WithdrawalAttempt.attempt_id == attempt_id).values(status="cancelled"))
            other.commit()
        return key
    withdrawal.write_intent = write_then_cancel
run_case("F cancelled before T2", 503,
         {"member": True, "yarn_rows": 1, "attempt": "cancelled", "intent": True, "cancel": False}, 6,
         f_setup, restore_write_intent)

failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
