"""Re-purge after a restore from backup (paper A, protocol P, design document 5.5).

Run AFTER restoring a backup and BEFORE starting the service, with the backup timer stopped:

  python -m scripts.withdrawal_repurge --backup daily-20261217T190000Z.dump --state /app/storage/repurge-state.json

  0  The backup age (from its file name, fixed before the dump) must be below
     retention - DELTA - epsilon at the time the record list was read; otherwise stop, delete nothing.
  1  List every record in the records bucket (all pages), read every intent record that has no cancel
     record, and save the list and those contents atomically to --state. If one cannot be read, stop:
     nothing is saved or deleted. A re-run with the same --state uses only the saved data (a record
     may expire in between, which could flip a decision or leave a member undeleted).
     For each intent record with no cancel record whose attempt in the restored DB is not cancelled
     (no row counts as not cancelled): delete the member whose id AND created_at match, and the photos.
  2  Settle pending attempts: intent record and no cancel record -> done, else cancelled
     (presumed commit: after a restore nobody can tell whether such an attempt committed).
  3  Cancelled attempts with no cancel record: write it.
  4  Print a report. Exit 0 done, 2 refused (backup too old), 1 error.

Safe to interrupt and run again (same --state). The state file holds member ids and social account ids
(owner-only file): delete it once the service has started, not before.
"""
import argparse
import json
import logging
import os
import re
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, select, update, func

from app.config import settings
from app.db import SessionLocal
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.storage import Storage, get_private_storage, get_records_storage
from app.provider_unlink import FAILED, unlink_provider
from app.withdrawal import delete_photos
from app.withdrawal_records import (
    IntentRecord,
    Listing,
    decode_intent,
    encode_intent,
    list_records,
    read_intent,
    write_cancel_if_absent,
)

logger = logging.getLogger("withdrawal_repurge")
BACKUP_TIME = re.compile(r"(\d{8}T\d{6}Z)")


class TooOld(Exception):
    pass


class IntentUnreadable(Exception):
    """A listed intent record could not be read, so its member could not be deleted."""


@dataclass
class Report:
    backup: str = ""
    backup_age_hours: float = 0.0
    limit_hours: float = 0.0
    listed_at: str = ""
    reused_saved_list: bool = False
    members_deleted: list[str] = field(default_factory=list)       # attempt ids
    no_matching_member: list[str] = field(default_factory=list)    # already gone, or signed up after the backup
    photos_failed: list[str] = field(default_factory=list)
    unlink_failed: list[str] = field(default_factory=list)         # the cleanup script retries done rows
    settled_done: list[str] = field(default_factory=list)
    settled_cancelled: list[str] = field(default_factory=list)
    cancel_records_written: list[str] = field(default_factory=list)
    anomalies: list[str] = field(default_factory=list)             # done in DB but a cancel record exists
    cancel_records: list[str] = field(default_factory=list)        # every cancel record, for a person to check

    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=1)


def backup_time(name: str) -> datetime:
    m = BACKUP_TIME.search(name)
    if not m:
        raise ValueError(f"no UTC time like 20261217T190000Z in backup name {name!r}")
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def save_atomically(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_intents(records: Storage, listing: Listing) -> dict[uuid.UUID, IntentRecord]:
    """Contents of every intent record that may lead to a deletion (no cancel record)."""
    intents: dict[uuid.UUID, IntentRecord] = {}
    unreadable: list[str] = []
    for attempt_id in sorted(listing.intents - listing.cancels, key=str):
        try:
            intent = read_intent(records, attempt_id)
        except Exception:
            logger.exception("Could not read intent record: attempt=%s", attempt_id)
            intent = None
        if intent is None:
            unreadable.append(str(attempt_id))
        else:
            intents[attempt_id] = intent
    if unreadable:
        raise IntentUnreadable(f"{len(unreadable)} listed intent record(s) unreadable: {', '.join(unreadable)}")
    return intents


def load_state(state: Path, backup: str) -> tuple[Listing, dict[uuid.UUID, IntentRecord], datetime]:
    data = json.loads(state.read_text())
    if data["backup"] != backup:
        raise SystemExit(f"state file {state} belongs to backup {data['backup']}, not {backup}; move it away first")
    if "intents" not in data:
        raise SystemExit(f"state file {state} has no record contents (older format); move it away first")
    intents = {uuid.UUID(k): decode_intent(v.encode()) for k, v in data["intents"].items()}
    return Listing.from_json(data["listing"]), intents, datetime.fromisoformat(data["listed_at"])


def save_state(state: Path, backup: str, listing: Listing, intents: dict[uuid.UUID, IntentRecord],
               listed_at: datetime) -> None:
    save_atomically(state, json.dumps({
        "backup": backup,
        "listed_at": listed_at.isoformat(),
        "listing": listing.to_json(),
        "intents": {str(k): encode_intent(v).decode() for k, v in intents.items()},
    }))


def attempt_statuses() -> dict[uuid.UUID, str]:
    with SessionLocal() as db:
        return dict(db.execute(select(WithdrawalAttempt.attempt_id, WithdrawalAttempt.status)).all())


def delete_member(user_id: int, created_at: datetime) -> bool:
    """Delete the member only if BOTH id and sign-up time match (a reused id is a different person)."""
    with SessionLocal() as db:
        n = db.execute(
            delete(User).where(User.id == user_id, User.created_at == created_at)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
    return n == 1


def step1_delete_members(listing: Listing, intents: dict[uuid.UUID, IntentRecord], photos: Storage, report: Report) -> None:
    statuses = attempt_statuses()
    for attempt_id in sorted(listing.intents, key=str):
        if attempt_id in listing.cancels or statuses.get(attempt_id) == "cancelled":
            continue
        intent = intents[attempt_id]
        if delete_member(intent.user_id, intent.created_at):
            report.members_deleted.append(str(attempt_id))
        else:
            report.no_matching_member.append(str(attempt_id))
        if not delete_photos(attempt_id, intent.photo_keys, photos):
            report.photos_failed.append(str(attempt_id))
        # The restore brought the member back; unlink again (an attempt row that the restored DB does
        # not have is never retried by the cleanup script, so try here too).
        if unlink_provider(intent.provider, intent.provider_id)[0] == FAILED:
            report.unlink_failed.append(str(attempt_id))


def step2_settle_pending(listing: Listing, report: Report) -> None:
    with SessionLocal() as db:
        pending = db.scalars(select(WithdrawalAttempt.attempt_id).where(WithdrawalAttempt.status == "pending")).all()
    for attempt_id in pending:
        target = "done" if attempt_id in listing.intents and attempt_id not in listing.cancels else "cancelled"
        with SessionLocal() as db:
            n = db.execute(
                update(WithdrawalAttempt)
                .where(WithdrawalAttempt.attempt_id == attempt_id, WithdrawalAttempt.status == "pending")
                .values(status=target, updated_at=func.now())
            ).rowcount
            db.commit()
        if n == 1:
            (report.settled_done if target == "done" else report.settled_cancelled).append(str(attempt_id))


def step3_cancel_records(listing: Listing, records: Storage, report: Report) -> None:
    statuses = attempt_statuses()
    for attempt_id, status in statuses.items():
        if status == "cancelled" and attempt_id not in listing.cancels:
            if write_cancel_if_absent(records, attempt_id):
                report.cancel_records_written.append(str(attempt_id))
        if status == "done" and attempt_id in listing.cancels:
            report.anomalies.append(str(attempt_id))
            logger.error("Anomaly: attempt done in DB but a cancel record exists: attempt=%s", attempt_id)


def run(records: Storage, photos: Storage, backup: str, state: Path,
        retention_seconds: int, delta_seconds: int, skew_seconds: int) -> Report:
    report = Report(backup=backup)
    taken = backup_time(backup)
    limit = timedelta(seconds=retention_seconds - delta_seconds - skew_seconds)
    report.limit_hours = round(limit.total_seconds() / 3600, 3)
    if state.exists():
        listing, intents, listed_at = load_state(state, backup)
        report.reused_saved_list = True
    else:
        listing = list_records(records)
        intents = read_intents(records, listing)
        listed_at = datetime.now(timezone.utc)  # the age is checked at the time everything was read
    report.listed_at = listed_at.isoformat()
    age = listed_at - taken
    report.backup_age_hours = round(age.total_seconds() / 3600, 3)
    if age >= limit:
        raise TooOld(report.to_json())
    if not report.reused_saved_list:
        save_state(state, backup, listing, intents, listed_at)  # before the first deletion
    report.cancel_records = sorted(map(str, listing.cancels))
    step1_delete_members(listing, intents, photos, report)
    step2_settle_pending(listing, report)
    step3_cancel_records(listing, records, report)
    return report


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backup", required=True, help="file name of the restored backup, e.g. daily-20261217T190000Z.dump")
    parser.add_argument("--state", required=True, type=Path, help="where to keep the saved record list")
    args = parser.parse_args()
    try:
        report = run(get_records_storage(), get_private_storage(), args.backup, args.state,
                     settings.withdrawal_record_retention_seconds, settings.withdrawal_delta_seconds,
                     settings.withdrawal_clock_skew_seconds)
    except TooOld as exc:
        print("REFUSED: backup too old for the withdrawal records; nothing was deleted\n" + str(exc))
        return 2
    except IntentUnreadable as exc:
        print(f"STOPPED: {exc}; nothing was deleted. Run it again; if it repeats, a person must look")
        return 1
    except Exception:
        logger.exception("Re-purge failed; run it again with the same --state")
        return 1
    print(report.to_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
