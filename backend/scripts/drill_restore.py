"""Paper A: restore drill in the TEST environment (~/hankovillage-sua), driven by deploy/drill_restore.sh.

Real: the test server's database, the hanko-test-* OCI buckets (records, photos), deploy/backup.sh
(cleanup, snapshot check, upload), pg_restore over the test database, the re-purge script.
Replaced: only the Kakao re-authentication (the token is taken as the provider id).

  prepare   D2 signs up and stays; D3 signs up and withdraws (both before the backup)
  withdraw  after the backup: D1 (signed up before it) withdraws; D4 signs up
  check     after restore + re-purge: D1 gone with its photos, D2 kept, D3 gone, D4 gone (lost by
            the restore: it signed up after the backup and must be told to sign up again)

Ids go to /drill/drill.json (a host folder). Nothing personal: test members only.
"""
import asyncio
import json
import os
import time
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

import app.routers.auth as auth
from app.db import SessionLocal
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.storage import get_private_storage, get_records_storage
from app.withdrawal_records import cancel_key, intent_key

STATE = Path("/drill/drill.json")
EXTRA = int(os.environ.get("DRILL_EXTRA", "0"))  # more members who withdraw after the backup
photos = get_private_storage()
records = get_records_storage()
auth.VERIFIERS["kakao"] = lambda token, max_age: token


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(ids: dict) -> None:
    STATE.write_text(json.dumps(ids, indent=1))


def make_member(tag: str) -> dict:
    pid = f"drill-{uuid.uuid4().hex}"
    key = f"yarn/drill-{tag}-{uuid.uuid4().hex}.jpg"
    with SessionLocal() as db:
        user = User(nickname=f"d{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="y", label_image_key=key))
        db.commit()
        info = {"id": user.id, "created_at": user.created_at.isoformat(), "pid": pid, "photo": key}
    photos.put(key, b"x", "image/jpeg")
    photos.put(thumb_key(key), b"x", "image/jpeg")
    return info


def withdraw(member: dict) -> None:
    with SessionLocal() as db:
        before = set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())
    t = time.monotonic()  # timed: the withdrawal request and its photo deletion, not the attempt-list reads
    db = SessionLocal()
    try:
        response = auth.withdraw(auth.WithdrawalRequest(token=member["pid"]), user=db.get(User, member["id"]), db=db)
    finally:
        db.close()
    if response.background is not None:
        asyncio.run(response.background())
    member["seconds"] = time.monotonic() - t
    with SessionLocal() as db:
        new = set(db.scalars(select(WithdrawalAttempt.attempt_id)).all()) - before
    member["answer"] = response.status_code
    member["attempt"] = str(new.pop()) if len(new) == 1 else None


def present(member: dict) -> bool:
    with SessionLocal() as db:
        return db.scalars(select(User.id).where(
            User.id == member["id"], User.created_at == datetime.fromisoformat(member["created_at"]))).first() is not None


def prepare() -> None:
    ids = {"D1": make_member("D1"), "D2": make_member("D2"), "D3": make_member("D3")}
    withdraw(ids["D3"])
    ids["extra"] = [make_member(f"E{i}") for i in range(EXTRA)]
    save(ids)
    print(f"prepare: D1 D2 D3 signed up; D3 withdrew: answer {ids['D3']['answer']}, present={present(ids['D3'])}")


def after_backup() -> None:
    ids = load()
    withdraw(ids["D1"])
    for m in ids["extra"]:
        withdraw(m)
    after = [ids["D1"]] + ids["extra"]
    total = sum(m["seconds"] for m in after)
    print(f"withdraw: {len(after)} members withdrew after the backup (D1 + {len(ids['extra'])} more): "
          f"answers {sorted(set(m['answer'] for m in after))}, withdrawal handling {total:.1f} s, "
          f"mean {total / len(after):.3f} s, max {max(m['seconds'] for m in after):.3f} s")
    ids["D4"] = make_member("D4")
    save(ids)
    print(f"withdraw: D1 withdrew after the backup: answer {ids['D1']['answer']}, present={present(ids['D1'])}, "
          f"intent record in OCI={records.exists(intent_key(uuid.UUID(ids['D1']['attempt'])))}; D4 signed up")


results: list[bool] = []


def check(ok: bool, label: str) -> None:
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + label)


def verify() -> int:
    ids = load()
    d1 = ids["D1"]
    check(not present(d1), f"D1 (withdrew after the backup) gone after the re-purge: present={present(d1)}")
    check(not photos.exists(d1["photo"]) and not photos.exists(thumb_key(d1["photo"])),
          f"D1 photo and thumbnail not in OCI: photo={photos.exists(d1['photo'])}")
    with SessionLocal() as db:
        row = db.get(WithdrawalAttempt, uuid.UUID(d1["attempt"]))
    check(row is None and not records.exists(cancel_key(uuid.UUID(d1["attempt"]))),
          f"D1 attempt row not in the restored DB (made after the backup): {row is None}; no cancel record")
    check(present(ids["D2"]), f"D2 (never withdrew) kept: present={present(ids['D2'])}")
    check(not present(ids["D3"]), f"D3 (withdrew before the backup) gone: present={present(ids['D3'])}")
    check(not present(ids["D4"]), f"D4 (signed up after the backup) lost by the restore: present={present(ids['D4'])} "
          "(expected; such members are told to sign up again)")
    if ids.get("extra"):
        left = [m["id"] for m in ids["extra"] if present(m)]
        photos_left = [m["id"] for m in ids["extra"] if photos.exists(m["photo"])]
        check(not left and not photos_left,
              f"{len(ids['extra'])} more members gone after the re-purge: left={len(left)}, photos left={len(photos_left)}")
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit({"prepare": prepare, "withdraw": after_backup, "check": verify}[sys.argv[1]]() or 0)
