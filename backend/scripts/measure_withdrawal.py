"""Paper A: how much time protocol P adds to one withdrawal (TEST environment only).

Run by deploy/measure_withdrawal.sh. For each of N pairs, two fresh test members are made the same
way as in the restore drill (one yarn photo + thumbnail). One withdraws through the current API
(protocol P: T1, intent record in OCI, T2, then photo deletion and social unlink in the background).
The other is deleted the way the API did BEFORE protocol P (commit 608754b^): collect photo keys,
one DELETE on users, commit, delete the photo files. The two kinds alternate, so slow periods of
the network or the database hit both kinds alike.

Timed for both: from the start of the deletion until the photos are deleted (and, for P, the
unlink step is done), as in the drill. Member creation is not timed.

Side effects: N intent records stay in the test records bucket (the retention rule blocks their
deletion for its period; the next drill's re-purge reads them as "no matching member").
Nothing personal: test members only. Prints no ids, no keys.
"""
import asyncio
import os
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select

import app.routers.auth as auth
from app.config import settings
from app.db import SessionLocal
from app.models.pattern import Pattern
from app.models.user import User
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.routers.photos import delete_photo_files
from app.storage import get_private_storage

N = int(os.environ.get("MEASURE_PAIRS", "1000"))
photos = get_private_storage()
auth.VERIFIERS["kakao"] = lambda token, max_age: token  # as in the drill: the token is the provider id


def make_member(tag: str) -> tuple[int, str]:
    pid = f"measure-{uuid.uuid4().hex}"
    key = f"yarn/measure-{tag}-{uuid.uuid4().hex}.jpg"
    with SessionLocal() as db:
        user = User(nickname=f"m{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="y", label_image_key=key))
        db.commit()
        user_id = user.id
    photos.put(key, b"x", "image/jpeg")
    photos.put(thumb_key(key), b"x", "image/jpeg")
    return user_id, pid


def withdraw_with_p(user_id: int, pid: str) -> tuple[float, int]:
    t = time.monotonic()
    db = SessionLocal()
    try:
        response = auth.withdraw(auth.WithdrawalRequest(token=pid), user=db.get(User, user_id), db=db)
    finally:
        db.close()
    if response.background is not None:
        asyncio.run(response.background())
    return time.monotonic() - t, response.status_code


def withdraw_before_p(user_id: int) -> float:
    """The withdrawal body of the API before protocol P (608754b^), without the re-authentication."""
    t = time.monotonic()
    with SessionLocal() as db:
        user = db.get(User, user_id)
        keys = [user.profile_image_key]
        keys += db.scalars(select(Yarn.label_image_key).where(Yarn.user_id == user_id)).all()
        keys += db.scalars(select(Pattern.finished_photo_key).where(Pattern.user_id == user_id)).all()
        db.execute(delete(User).where(User.id == user_id).execution_options(synchronize_session=False))
        db.commit()
    for key in keys:
        delete_photo_files(photos, key)
    return time.monotonic() - t


def summary(name: str, xs: list[float]) -> str:
    xs = sorted(xs)
    p95 = xs[max(0, round(0.95 * len(xs)) - 1)]
    return (f"{name}: n={len(xs)} mean {statistics.mean(xs):.3f} s, median {statistics.median(xs):.3f} s, "
            f"p95 {p95:.3f} s, max {xs[-1]:.3f} s")


def main() -> int:
    if not settings.oci_records_bucket.startswith("hanko-test"):
        print("STOP: records bucket is not a test bucket")
        return 1
    print(f"measure: {N} pairs, kakao unlink {'configured' if settings.kakao_admin_key else 'not configured'}")
    with_p: list[float] = []
    before_p: list[float] = []
    answers: set[int] = set()
    made: list[int] = []  # members made by THIS run (an interrupted earlier run may have left some)
    for i in range(N):
        a, b = make_member(f"P{i}"), make_member(f"B{i}")
        made += [a[0], b[0]]
        if i % 2 == 0:  # alternate which kind goes first
            s, code = withdraw_with_p(*a)
            with_p.append(s)
            before_p.append(withdraw_before_p(b[0]))
        else:
            before_p.append(withdraw_before_p(b[0]))
            s, code = withdraw_with_p(*a)
            with_p.append(s)
        answers.add(code)
        if (i + 1) % 100 == 0:
            print(f"measure: {i + 1}/{N}")
    with SessionLocal() as db:
        left = db.scalars(select(User.id).where(User.id.in_(made))).all() if made else []
    print(summary("with P    ", with_p))
    print(summary("before P  ", before_p))
    print(f"added by P: mean {statistics.mean(with_p) - statistics.mean(before_p):.3f} s, "
          f"median {statistics.median(with_p) - statistics.median(before_p):.3f} s")
    print(f"answers of P {sorted(answers)}, members of this run left in the database: {len(left)}")
    return 0 if answers == {204} and not left else 1


if __name__ == "__main__":
    sys.exit(main())
