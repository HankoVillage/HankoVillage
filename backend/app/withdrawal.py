"""Account withdrawal, protocol P of paper A (design document 5.2).

    T1      insert a withdrawal_attempts row (pending) and commit; it holds no member data
    record  write the intent record withdrawals/<attempt_id>.json once (records bucket)
    T2      lock the member, yarn and pattern rows; collect the photo keys again and stop if one
            is not in the record; DELETE the member (foreign keys cascade); LAST, change the
            attempt pending -> done (must be exactly 1 row, else roll back); COMMIT
    after   success: delete the photos, then set photos_deleted_at
            failure: answer first, then cancel the attempt conditionally (pending -> cancelled)
                     and write the cancel record only if that changed exactly 1 row

Why the conditional changes matter: when the COMMIT of T2 raises, the server cannot tell whether
it committed. If it did, the attempt is already done, the conditional cancel changes 0 rows and
no cancel record is written, so a restore from an older backup still deletes the account
(paper: variants M4 and M5). Attempts left pending (server stopped, cancel failed) are cancelled
by the cleanup script once older than DELTA.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models.pattern import Pattern
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.storage import Storage
from app.withdrawal_records import write_cancel_if_absent, write_intent

logger = logging.getLogger(__name__)


class WithdrawalFailed(Exception):
    """The account was not (or may not have been) deleted. attempt_id is set once T1 committed."""

    def __init__(self, step: str, attempt_id: uuid.UUID | None) -> None:
        self.step = step
        self.attempt_id = attempt_id
        super().__init__(step)


@dataclass(frozen=True)
class Withdrawn:
    attempt_id: uuid.UUID
    photo_keys: tuple[str, ...]


def collect_photo_keys(db: Session, user_id: int, lock: bool) -> list[str]:
    """Photo keys of the member: profile, yarn labels, finished patterns. lock=True takes row locks."""
    user_q = select(User.profile_image_key).where(User.id == user_id)
    yarn_q = select(Yarn.label_image_key).where(Yarn.user_id == user_id)
    pattern_q = select(Pattern.finished_photo_key).where(Pattern.user_id == user_id)
    if lock:
        user_q, yarn_q, pattern_q = user_q.with_for_update(), yarn_q.with_for_update(), pattern_q.with_for_update()
    keys = [db.scalars(user_q).one_or_none()]
    keys += db.scalars(yarn_q).all()
    keys += db.scalars(pattern_q).all()
    return [k for k in keys if k]


def withdraw_account(db: Session, user_id: int, records: Storage) -> Withdrawn:
    """Run T1, the intent record and T2. Raises WithdrawalFailed; the caller then cancels the attempt."""
    created_at: datetime = db.scalars(select(User.created_at).where(User.id == user_id)).one()

    # T1: the attempt row, committed before anything else.
    attempt = WithdrawalAttempt()
    db.add(attempt)
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.error("Withdrawal T1 failed: user_id=%s", user_id, exc_info=True)
        raise WithdrawalFailed("t1", None) from None
    attempt_id, requested_at = attempt.attempt_id, attempt.requested_at

    # Intent record, written once. Any failure (even a timeout after which it may exist) fails the attempt.
    photo_keys = collect_photo_keys(db, user_id, lock=False)
    db.rollback()  # end the read-only transaction before the network call
    try:
        write_intent(records, attempt_id, user_id, created_at, requested_at, photo_keys)
    except Exception:
        logger.error("Withdrawal record write failed: user_id=%s attempt=%s", user_id, attempt_id, exc_info=True)
        raise WithdrawalFailed("record", attempt_id) from None

    # T2.
    try:
        still_there = db.scalars(
            select(User.id).where(User.id == user_id, User.created_at == created_at).with_for_update()
        ).one_or_none()
        if still_there is None:
            raise WithdrawalFailed("member_changed", attempt_id)
        current = collect_photo_keys(db, user_id, lock=True)
        if not set(current) <= set(photo_keys):
            # A photo was added after the record was written: the record could not delete it.
            raise WithdrawalFailed("photo_keys_changed", attempt_id)
        db.execute(delete(User).where(User.id == user_id).execution_options(synchronize_session=False))
        changed = db.execute(
            update(WithdrawalAttempt)
            .where(WithdrawalAttempt.attempt_id == attempt_id, WithdrawalAttempt.status == "pending")
            .values(status="done", updated_at=func.now())
            .execution_options(synchronize_session=False)
        ).rowcount
        if changed != 1:
            raise WithdrawalFailed("attempt_not_pending", attempt_id)
        db.commit()
    except WithdrawalFailed as exc:
        db.rollback()
        logger.warning("Withdrawal stopped in T2: step=%s user_id=%s attempt=%s", exc.step, user_id, attempt_id)
        raise
    except Exception:
        # Includes an exception from COMMIT itself: it may have committed. The conditional cancel
        # afterwards finds out (0 rows if the attempt is done).
        db.rollback()
        logger.error("Withdrawal T2 failed: user_id=%s attempt=%s", user_id, attempt_id, exc_info=True)
        raise WithdrawalFailed("t2", attempt_id) from None
    return Withdrawn(attempt_id=attempt_id, photo_keys=tuple(photo_keys))


def cancel_attempt(attempt_id: uuid.UUID, records: Storage) -> str:
    """After a failure answer: pending -> cancelled (conditional), then the cancel record only if 1 row changed.

    Returns what happened: "cancelled", "not_pending" (done or already cancelled: no cancel record),
    or "failed" (still pending; the cleanup script will cancel it after DELTA).
    """
    try:
        with SessionLocal() as db:
            changed = db.execute(
                update(WithdrawalAttempt)
                .where(WithdrawalAttempt.attempt_id == attempt_id, WithdrawalAttempt.status == "pending")
                .values(status="cancelled", updated_at=func.now())
            ).rowcount
            db.commit()
    except Exception:
        logger.error("Withdrawal cancel failed, left pending: attempt=%s", attempt_id, exc_info=True)
        return "failed"
    if changed != 1:
        logger.warning("Withdrawal cancel changed no row (already done or cancelled): attempt=%s", attempt_id)
        return "not_pending"
    try:
        write_cancel_if_absent(records, attempt_id)
    except Exception:
        # The DB says cancelled; the cleanup script adds missing cancel records.
        logger.error("Withdrawal cancel record write failed: attempt=%s", attempt_id, exc_info=True)
    return "cancelled"


def delete_photos(attempt_id: uuid.UUID, photo_keys: tuple[str, ...], photos: Storage) -> bool:
    """Delete photos and thumbnails, then set photos_deleted_at. Safe to repeat (missing files are fine).

    Returns False if any delete failed; photos_deleted_at then stays empty and the cleanup script retries.
    """
    ok = True
    for key in photo_keys:
        for k in (key, thumb_key(key)):
            try:
                photos.delete(k)
            except Exception:
                ok = False
                logger.warning("Could not delete photo %s of attempt %s", k, attempt_id, exc_info=True)
    if not ok:
        return False
    try:
        with SessionLocal() as db:
            db.execute(
                update(WithdrawalAttempt)
                .where(WithdrawalAttempt.attempt_id == attempt_id)
                .values(photos_deleted_at=func.now(), updated_at=func.now())
            )
            db.commit()
    except Exception:
        logger.error("Could not mark photos deleted: attempt=%s", attempt_id, exc_info=True)
        return False
    return True
