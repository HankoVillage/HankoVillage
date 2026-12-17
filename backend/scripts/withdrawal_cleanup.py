"""Withdrawal cleanup (paper A, protocol P, design document 5.4 steps 1-5).

Run daily, and on the production design from the backup timer BEFORE the backup snapshot check:

  python -m scripts.withdrawal_cleanup

  1  attempts pending longer than DELTA: cancel conditionally (pending -> cancelled), one row at a
     time with FOR UPDATE SKIP LOCKED so an attempt whose T2 is committing (it holds the row lock
     after its conditional update) is skipped, and write the cancel record only if 1 row changed
     (presumed abort while the server is alive)
  2  cancelled attempts without a cancel record: write it
  3  done attempts whose photos are not deleted yet: delete them again, keys from the intent record
  4  report done attempts whose photos are still not deleted after PHOTO_REPORT (before the record,
     the only place with the photo keys, expires)
  5  delete attempt rows older than the record retention (17 days)

Prints one summary line; exit code 1 if a step raised.
"""
import json
import logging
import sys
import uuid
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select, text, update

from app.config import settings
from app.db import SessionLocal
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.storage import Storage, get_private_storage, get_records_storage
from app.provider_unlink import FAILED, NOT_CONFIGURED, NOT_LINKED, NOT_NEEDED, UNLINKED, unlink_after_withdrawal
from app.withdrawal import delete_photos
from app.withdrawal_records import read_intent, write_cancel_if_absent

logger = logging.getLogger("withdrawal_cleanup")


@dataclass
class Report:
    cancelled: list[uuid.UUID] = field(default_factory=list)          # step 1: pending -> cancelled
    skipped_locked: list[uuid.UUID] = field(default_factory=list)     # step 1: locked or changed meanwhile
    cancel_records_written: list[uuid.UUID] = field(default_factory=list)  # steps 1 and 2
    photos_deleted: list[uuid.UUID] = field(default_factory=list)     # step 3
    photos_failed: list[uuid.UUID] = field(default_factory=list)      # step 3: will retry tomorrow
    intent_missing: list[uuid.UUID] = field(default_factory=list)     # step 3: cannot find the keys
    photos_overdue: list[uuid.UUID] = field(default_factory=list)     # step 4: a person must look
    unlinked: list[uuid.UUID] = field(default_factory=list)           # step 4b: Kakao unlink done (or not needed)
    unlink_verified_absent: list[uuid.UUID] = field(default_factory=list)  # step 4b: unlink failed, not in Kakao's linked list
    unlink_failed: list[uuid.UUID] = field(default_factory=list)      # step 4b: will retry tomorrow
    unlink_not_configured: int = 0                                    # step 4b: no Admin key
    unlink_overdue: list[uuid.UUID] = field(default_factory=list)     # step 4b: a person must look
    rows_expired: int = 0                                             # step 5

    def summary(self) -> str:
        return json.dumps({k: (v if isinstance(v, int) else len(v)) for k, v in self.__dict__.items()})


def _older_than(seconds: int):
    # The DATABASE clock, the same one that set requested_at.
    return WithdrawalAttempt.requested_at < func.clock_timestamp() - func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def cancel_stale_pending(records: Storage, delta_seconds: int, report: Report) -> None:
    with SessionLocal() as db:
        candidates = db.scalars(
            select(WithdrawalAttempt.attempt_id).where(
                WithdrawalAttempt.status == "pending", _older_than(delta_seconds)
            )
        ).all()
    for attempt_id in candidates:
        with SessionLocal() as db:
            # Safety net: SKIP LOCKED never waits, but if it were removed by mistake, fail instead of hanging.
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            locked = db.scalars(
                select(WithdrawalAttempt.attempt_id)
                .where(
                    WithdrawalAttempt.attempt_id == attempt_id,
                    WithdrawalAttempt.status == "pending",
                    _older_than(delta_seconds),
                )
                .with_for_update(skip_locked=True)
            ).one_or_none()
            if locked is None:
                db.rollback()
                report.skipped_locked.append(attempt_id)
                continue
            changed = db.execute(
                update(WithdrawalAttempt)
                .where(WithdrawalAttempt.attempt_id == attempt_id, WithdrawalAttempt.status == "pending")
                .values(status="cancelled", updated_at=func.now())
            ).rowcount
            db.commit()
        if changed == 1:
            report.cancelled.append(attempt_id)
            if write_cancel_if_absent(records, attempt_id):
                report.cancel_records_written.append(attempt_id)


def add_missing_cancel_records(records: Storage, report: Report) -> None:
    with SessionLocal() as db:
        cancelled = db.scalars(
            select(WithdrawalAttempt.attempt_id).where(WithdrawalAttempt.status == "cancelled")
        ).all()
    for attempt_id in cancelled:
        if attempt_id in report.cancel_records_written:
            continue
        if write_cancel_if_absent(records, attempt_id):
            report.cancel_records_written.append(attempt_id)


def retry_photo_deletion(records: Storage, photos: Storage, report_seconds: int, report: Report) -> None:
    with SessionLocal() as db:
        rows = db.execute(
            select(WithdrawalAttempt.attempt_id, _older_than(report_seconds)).where(
                WithdrawalAttempt.status == "done", WithdrawalAttempt.photos_deleted_at.is_(None)
            )
        ).all()
    for attempt_id, overdue in rows:
        intent = read_intent(records, attempt_id)
        if intent is None:
            report.intent_missing.append(attempt_id)
        elif delete_photos(attempt_id, intent.photo_keys, photos):
            report.photos_deleted.append(attempt_id)
            continue
        else:
            report.photos_failed.append(attempt_id)
        if overdue:
            report.photos_overdue.append(attempt_id)
            logger.warning("Photos of a withdrawn account still not deleted after the report limit: attempt=%s", attempt_id)


def retry_provider_unlink(records: Storage, report_seconds: int, report: Report) -> None:
    with SessionLocal() as db:
        rows = db.execute(
            select(WithdrawalAttempt.attempt_id, _older_than(report_seconds)).where(
                WithdrawalAttempt.status == "done", WithdrawalAttempt.provider_unlinked_at.is_(None)
            )
        ).all()
    for attempt_id, overdue in rows:
        intent = read_intent(records, attempt_id)
        if intent is None:
            if attempt_id not in report.intent_missing:
                report.intent_missing.append(attempt_id)
            outcome = FAILED
        else:
            outcome = unlink_after_withdrawal(attempt_id, intent.provider, intent.provider_id)
        if outcome in (UNLINKED, NOT_NEEDED):
            report.unlinked.append(attempt_id)
            continue
        if outcome == NOT_LINKED:
            report.unlink_verified_absent.append(attempt_id)
            continue
        if outcome == NOT_CONFIGURED:
            report.unlink_not_configured += 1
        else:
            report.unlink_failed.append(attempt_id)
        if overdue:
            report.unlink_overdue.append(attempt_id)
            logger.warning("Social account of a withdrawn member still linked after the report limit: attempt=%s", attempt_id)


def expire_old_rows(retention_seconds: int, report: Report) -> None:
    with SessionLocal() as db:
        report.rows_expired = db.execute(
            delete(WithdrawalAttempt).where(_older_than(retention_seconds))
        ).rowcount
        db.commit()


def run(records: Storage, photos: Storage, delta_seconds: int, report_seconds: int, retention_seconds: int) -> Report:
    report = Report()
    cancel_stale_pending(records, delta_seconds, report)
    add_missing_cancel_records(records, report)
    retry_photo_deletion(records, photos, report_seconds, report)
    retry_provider_unlink(records, report_seconds, report)
    expire_old_rows(retention_seconds, report)
    return report


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        report = run(
            get_records_storage(),
            get_private_storage(),
            settings.withdrawal_delta_seconds,
            settings.withdrawal_photo_report_seconds,
            settings.withdrawal_record_retention_seconds,
        )
    except Exception:
        logger.exception("Withdrawal cleanup failed")
        return 1
    print("withdrawal_cleanup " + report.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
