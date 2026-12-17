"""Paper A, step 7: the withdrawal records and photo deletion against the REAL OCI test buckets.

Run inside the api container of the TEST environment (~/hankovillage-sua, STORAGE_BACKEND=oci):

  docker compose exec -T api python -m scripts.check_records_oci

It refuses to run unless every bucket starts with "hanko-test-".
Objects written to the records bucket cannot be removed by the server, and the retention rule
keeps them for a day: remove them in the console afterwards.

Checks
  1  intent record round trip through OCI (created_at to the microsecond)
  2  a second intent with the same attempt id is refused; the first stays as written
  3  the server cannot overwrite or delete a record; storage.delete reports the refusal
  4  two cancel writers at the same moment: exactly one writes, neither fails (x3)
  5  listing reads every page (page size 2) and finds the same records as one large page
  6  the real withdrawal endpoint, normal case: intent in OCI, photos removed from OCI, done
  7  the real withdrawal endpoint, photo added after the record: 503, cancel record in OCI
Exit code 0 only if every check passed.
"""
import asyncio
import sys
import threading
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

import app.routers.auth as auth
import app.withdrawal as withdrawal
from app.config import settings
from app.db import SessionLocal
from app.models.pattern import Pattern
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.storage import get_private_storage, get_records_storage
from app.withdrawal_records import (
    PREFIX,
    cancel_key,
    intent_key,
    list_records,
    read_intent,
    write_cancel_if_absent,
    write_intent,
)

buckets = (settings.oci_records_bucket, settings.oci_private_bucket)
if settings.storage_backend != "oci" or not all(b.startswith("hanko-test-") for b in buckets):
    sys.exit(f"STOP: needs STORAGE_BACKEND=oci and hanko-test-* buckets, got {settings.storage_backend} {buckets}")

records = get_records_storage()
photos = get_private_storage()
oci = records._oci
auth.VERIFIERS["kakao"] = lambda token, max_age: token  # stub: the token is the provider id

results: list[tuple[bool, str]] = []
written: list[str] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def denied(fn) -> str:
    try:
        fn()
    except oci.exceptions.ServiceError as e:
        return f"denied {e.status} {e.code}"
    except Exception as e:  # noqa: BLE001 - the type is the result
        return f"raised {type(e).__name__}"
    return "allowed"


# 1. Round trip.
a1 = uuid.uuid4()
created = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)
requested = datetime.now(timezone.utc)
key1 = write_intent(records, a1, 0, created, requested, ["profile/x.jpg", None, "yarn/y.jpg"])
written.append(key1)
rec = read_intent(records, a1)
check(rec is not None and rec.created_at == created and rec.user_id == 0 and rec.photo_keys == ("profile/x.jpg", "yarn/y.jpg"),
      f"1 intent round trip through OCI: created_at={rec and rec.created_at.isoformat()}")

# 2. Same attempt id again.
before = records.get(key1)
second = denied(lambda: write_intent(records, a1, 99, created, requested, []))
check(second == "raised FileExistsError" and records.get(key1) == before,
      f"2 second intent with the same id: {second}, first unchanged={records.get(key1) == before}")

# 3. No overwrite, no delete.
c, ns, b = records.client, records.namespace, records.bucket
over = denied(lambda: c.put_object(ns, b, key1, b"changed"))
dele = denied(lambda: c.delete_object(ns, b, key1))
wrapped = denied(lambda: records.delete(key1))
check(over.startswith(("denied 403", "denied 404")) and dele.startswith(("denied 403", "denied 404"))
      and wrapped == "raised RuntimeError"
      and records.get(key1) == before,
      f"3 overwrite {over}, delete {dele}, storage.delete {wrapped}, record unchanged={records.get(key1) == before}")

# 4. Two cancel writers at once.
for i in range(3):
    aid = uuid.uuid4()
    gate = threading.Barrier(2)
    outcome: list = []
    def writer():
        gate.wait()
        try:
            outcome.append(write_cancel_if_absent(records, aid))
        except Exception as e:  # noqa: BLE001
            outcome.append(f"{type(e).__name__} {getattr(e, 'status', '')} {getattr(e, 'code', '')}")
    threads = [threading.Thread(target=writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    written.append(cancel_key(aid))
    check(sorted(outcome, key=str) == [False, True] and records.exists(cancel_key(aid)),
          f"4 two cancel writers at once (round {i + 1}): {outcome}")

# 5. Listing over pages.
small = records.list_keys(PREFIX, page_size=2)
large = records.list_keys(PREFIX)
check(small == large and set(written) <= set(small) and len(small) > 2,
      f"5 listing with page size 2 ({len(small)} keys, {-(-len(small) // 2)} pages) equals one large page; "
      f"all written found={set(written) <= set(small)}")


# 6 and 7: the real endpoint against the test database and both test buckets.
def make_member(tag: str) -> tuple[int, str, list[str]]:
    pid = f"oci-{uuid.uuid4().hex}"
    keys = [f"profile/{tag}-{uuid.uuid4().hex}.jpg", f"yarn/{tag}-{uuid.uuid4().hex}.jpg",
            f"pattern/{tag}-{uuid.uuid4().hex}.jpg"]
    with SessionLocal() as db:
        user = User(nickname=f"o{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    profile_image_key=keys[0], terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="yarn", label_image_key=keys[1]))
        db.add(Pattern(user_id=user.id, title="pattern", tag="etc", finished_photo_key=keys[2]))
        db.commit()
        uid = user.id
    for k in keys:
        photos.put(k, b"x", "image/jpeg")
        photos.put(thumb_key(k), b"x", "image/jpeg")
    return uid, pid, keys


def withdraw(uid: int, pid: str):
    ids_before = attempt_ids()
    with SessionLocal() as db:
        response = auth.withdraw(auth.WithdrawalRequest(token=pid), user=db.get(User, uid), db=db)
    if response.background is not None:
        asyncio.run(response.background())
    new = attempt_ids() - ids_before
    return response, (new.pop() if len(new) == 1 else None)


def attempt_ids() -> set:
    with SessionLocal() as db:
        return set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())


def photo_files(keys: list[str]) -> int:
    return sum(photos.exists(k) + photos.exists(thumb_key(k)) for k in keys)


def db_state(uid: int, aid) -> tuple:
    with SessionLocal() as db:
        att = db.get(WithdrawalAttempt, aid) if aid else None
        return db.get(User, uid) is not None, att and att.status, bool(att and att.photos_deleted_at)


uid, pid, keys = make_member("A")
response, aid = withdraw(uid, pid)
member, status, photos_done = db_state(uid, aid)
rec = aid and read_intent(records, aid)
left = photo_files(keys)
check(response.status_code == 204 and not member and status == "done" and photos_done and left == 0
      and rec and set(rec.photo_keys) == set(keys) and not records.exists(cancel_key(aid)),
      f"6 endpoint normal: {response.status_code}, member={member}, {status}, photos_deleted_at={photos_done}, "
      f"photo files left in OCI={left}, intent in OCI with 3 keys={bool(rec and set(rec.photo_keys) == set(keys))}")

uid, pid, keys = make_member("C")
real_write_intent = withdrawal.write_intent
def write_then_add_photo(*args, **kwargs):
    key = real_write_intent(*args, **kwargs)
    with SessionLocal() as other:
        other.add(Yarn(user_id=uid, name="late", label_image_key=f"yarn/late-{uuid.uuid4().hex}.jpg"))
        other.commit()
    return key
withdrawal.write_intent = write_then_add_photo
try:
    response, aid = withdraw(uid, pid)
finally:
    withdrawal.write_intent = real_write_intent
member, status, _ = db_state(uid, aid)
left = photo_files(keys)
check(response.status_code == 503 and member and status == "cancelled" and left == 6
      and records.exists(intent_key(aid)) and records.exists(cancel_key(aid)),
      f"7 endpoint photo added: {response.status_code}, member={member}, {status}, photo files kept={left}, "
      f"intent and cancel record in OCI={records.exists(intent_key(aid)) and records.exists(cancel_key(aid))}")

# Remove what the server may remove: member C and its photos (the records stay; console, tomorrow).
with SessionLocal() as db:
    user = db.get(User, uid)
    if user:
        db.delete(user)
        db.commit()
for k in keys:
    photos.delete(k)
    photos.delete(thumb_key(k))

listing = list_records(records)
print(f"\nrecords bucket now: {len(listing.intents)} intent, {len(listing.cancels)} cancel records "
      f"(remove in the console after the retention day)")
failed = [label for ok, label in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
