"""Paper A: reproduce the shortest counterexamples of table 2 on the real system (driven by
deploy/check_variants.sh). THROWAWAY test databases only.

Each case runs the model's shortest event sequence (python3 model.py --delay) twice, on a fresh
database each time: once with protocol P and once with the variant (one mechanism removed). The
variant is a substitution made INSIDE this test process; production code has no variant switch.

Real: the service code (endpoint, T1, intent record, T2, cancel, re-purge), PostgreSQL 16, the
backup script with the snapshot check (or a plain pg_dump for M12), pg_restore into a new database.
Emulated (stated in the output):
  - the records bucket is a local folder; for P in M3, a wrapper refuses delete and overwrite as
    the real OCI bucket did (403 RetentionRuleViolation / 404, measured by check_records_oci);
  - "the record expires" (M10, M12) is the intent record being deleted;
  - "total loss of the server" (M2) is deleting the server-disk folder (the database is replaced
    by the restore anyway);
  - "T2 checks passed, commit in progress" across the backup: the real T2 COMMIT is held (the
    transaction stays open) until the driver has taken the backup;
  - social re-authentication is a stub; no Kakao Admin key is set, so nothing is unlinked.

Cases (I1 = no resurrection, I2 = unrelated account not deleted, C = confirmable cancel kept):
  M1  intent record after T2          T2 commits across the backup, server stops before the record
  M2  records on the server disk      T2 commits across the backup, total loss of the server
  M3  no retention rule               T2 commits across the backup, compromise deletes the record
  M4  unconditional cancel            T2 commits across the backup, answer lost, cancel + cancel record
  M5  cancel record before DB cancel  T2 commits across the backup, answer lost, cancel record first
  M6  re-purge matches id only        restore, re-purge; B signs up with A's id; backup, restore, re-purge
  M9  re-purge ignores the DB status  record answer lost, DB cancel committed, no cancel record, backup
  M10 no backup age check             old backup, record expired
  M12 no snapshot check               attempt pending longer than DELTA at the backup, record expired

Usage: python -m scripts.check_variants_phases <case> <P|V> <phase>
"""
import asyncio
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, select, update

import app.routers.auth as auth
import app.withdrawal as withdrawal
import scripts.withdrawal_repurge as repurge
from app.db import SessionLocal
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.storage import LocalStorage
from app.withdrawal_records import cancel_key, intent_key, list_records

RP = Path("/rp")
STATE = RP / "ids.json"
RETENTION, DELTA, SKEW = 17 * 24 * 3600, 300, 600
CASE, MODE, PHASE = sys.argv[1], sys.argv[2], sys.argv[3]
VARIANT = MODE == "V"


class RetainedStorage(LocalStorage):
    """P in M3: the bucket refuses delete and overwrite, as measured on OCI (emulated here)."""

    def delete(self, key: str) -> None:
        raise PermissionError("refused: retention rule (emulated; measured on OCI as 403/404)")

    def put(self, key: str, data: bytes, content_type: str) -> None:
        if self.exists(key):
            raise PermissionError("refused: retention rule (emulated)")
        super().put(key, data, content_type)


# Where the intent records live. M2's variant keeps them on the server disk (lost with the server).
if CASE == "M2" and VARIANT:
    records = LocalStorage(str(RP / "server-disk" / "records"))
elif CASE == "M3" and not VARIANT:
    records = RetainedStorage(str(RP / "records"))
else:
    records = LocalStorage(str(RP / "records"))
photos = LocalStorage(str(RP / "photos"))
auth.get_records_storage = lambda: records
auth.get_private_storage = lambda: photos
auth.VERIFIERS["kakao"] = lambda token, max_age: token


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(ids: dict) -> None:
    STATE.write_text(json.dumps(ids, indent=1))


def make_member(tag: str) -> dict:
    pid = f"vr-{uuid.uuid4().hex}"
    key = f"yarn/{tag}-{uuid.uuid4().hex}.jpg"
    with SessionLocal() as db:
        user = User(nickname=f"v{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="y", label_image_key=key))
        db.commit()
        info = {"id": user.id, "created_at": user.created_at.isoformat(), "pid": pid}
    photos.put(key, b"x", "image/jpeg")
    photos.put(thumb_key(key), b"x", "image/jpeg")
    return info


def attempt_ids() -> set:
    with SessionLocal() as db:
        return set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())


def present(member: dict) -> bool:
    with SessionLocal() as db:
        return db.scalars(select(User.id).where(
            User.id == member["id"], User.created_at == datetime.fromisoformat(member["created_at"]))).first() is not None


def status(attempt: str | None) -> str | None:
    if not attempt:
        return None
    with SessionLocal() as db:
        row = db.get(WithdrawalAttempt, uuid.UUID(attempt))
        return None if row is None else row.status


# --- variant pieces (test process only) ------------------------------------------------------

def unconditional_cancel(attempt_id: uuid.UUID, recs) -> str:
    """M4: cancel with no status condition, then the cancel record."""
    with SessionLocal() as db:
        db.execute(update(WithdrawalAttempt).where(WithdrawalAttempt.attempt_id == attempt_id)
                   .values(status="cancelled", updated_at=func.now()))
        db.commit()
    withdrawal.write_cancel_if_absent(recs, attempt_id)
    return "cancelled"


def cancel_record_first(attempt_id: uuid.UUID, recs) -> str:
    """M5: the cancel record first, then the conditional DB cancel."""
    withdrawal.write_cancel_if_absent(recs, attempt_id)
    with SessionLocal() as db:
        db.execute(update(WithdrawalAttempt)
                   .where(WithdrawalAttempt.attempt_id == attempt_id, WithdrawalAttempt.status == "pending")
                   .values(status="cancelled", updated_at=func.now()))
        db.commit()
    return "cancelled"


def withdraw(member: dict, *, hold_t2: bool = False, answer_lost: bool = False, stop_before_t2: bool = False,
             record_answer_lost: bool = False, no_cancel_record: bool = False, run_background: bool = True) -> dict:
    """Call the real endpoint. hold_t2: the T2 COMMIT waits for /rp/go (the driver backs up meanwhile)."""
    before = attempt_ids()
    real_account, real_put_new = auth.withdraw_account, records.put_new
    real_wca, real_write_intent = withdrawal.write_cancel_if_absent, withdrawal.write_intent
    if CASE == "M1" and VARIANT:
        # The record would be written after T2; the server stops right after T2 commits, so never.
        withdrawal.write_intent = lambda *a, **k: None
    if CASE == "M4" and VARIANT:
        auth.cancel_attempt = unconditional_cancel
    if CASE == "M5" and VARIANT:
        auth.cancel_attempt = cancel_record_first
    if record_answer_lost:
        def put_then_lose(key, data, content_type):
            ok = real_put_new(key, data, content_type)
            if key.endswith(".json"):
                raise TimeoutError("injected: record written, answer lost")
            return ok
        records.put_new = put_then_lose
    if no_cancel_record:
        withdrawal.write_cancel_if_absent = lambda *a, **k: (_ for _ in ()).throw(OSError("injected: server stopped"))

    def wrapped(db, user_id, recs):
        real_commit, calls = db.commit, {"n": 0}

        def commit():
            calls["n"] += 1
            if calls["n"] != 2:
                return real_commit()
            if stop_before_t2:
                raise RuntimeError("injected: server stopped before T2 committed")
            if hold_t2:
                (RP / "ready").touch()
                deadline = time.monotonic() + 300
                while not (RP / "go").exists():
                    if time.monotonic() > deadline:
                        raise RuntimeError("driver never released the held T2")
                    time.sleep(0.1)
            real_commit()
            if answer_lost:
                raise RuntimeError("injected: T2 committed, answer lost")
        db.commit = commit
        return real_account(db, user_id, recs)

    auth.withdraw_account = wrapped
    db = SessionLocal()
    try:
        response = auth.withdraw(auth.WithdrawalRequest(token=member["pid"]), user=db.get(User, member["id"]), db=db)
        code = response.status_code
        if run_background and response.background is not None:
            asyncio.run(response.background())
    finally:
        db.close()
        auth.withdraw_account, records.put_new = real_account, real_put_new
        withdrawal.write_cancel_if_absent, withdrawal.write_intent = real_wca, real_write_intent
    new = attempt_ids() - before
    attempt = str(new.pop()) if len(new) == 1 else None
    return {"code": code, "attempt": attempt}


# --- phases ----------------------------------------------------------------------------------

def start() -> None:
    """Before the backup. For the held cases this process keeps T2's COMMIT open across the backup."""
    ids = load()
    if CASE == "M6":
        ids["A"] = make_member("A")
        ids["A"].update(withdraw(ids["A"], stop_before_t2=True, run_background=False))
    elif CASE == "M9":
        ids["A"] = make_member("A")
        ids["A"].update(withdraw(ids["A"], record_answer_lost=True, no_cancel_record=True))
    else:
        ids["A"] = make_member("A")
        save(ids)
        lost = CASE in ("M4", "M5")
        # M1: the server stops right after T2 commits (nothing in the background).
        ids["A"].update(withdraw(ids["A"], hold_t2=True, answer_lost=lost, run_background=CASE != "M1"))
    a = ids["A"]
    a["after_start"] = {"present": present(a), "status": status(a.get("attempt")),
                        "intent": bool(a.get("attempt")) and records.exists(intent_key(uuid.UUID(a["attempt"]))),
                        "cancel_record": bool(a.get("attempt")) and records.exists(cancel_key(uuid.UUID(a["attempt"])))}
    save(ids)
    print(f"start {CASE}/{MODE}: answer {a['code']}, live DB: member present={a['after_start']['present']}, "
          f"attempt={a['after_start']['status']}, intent record={a['after_start']['intent']}, "
          f"cancel record={a['after_start']['cancel_record']}")


def after() -> None:
    """After the T2 commit, before the restore: the case's remaining events."""
    ids = load()
    key = intent_key(uuid.UUID(ids["A"]["attempt"])) if ids["A"].get("attempt") else None
    if CASE == "M2":
        lost = RP / "server-disk"
        n = sum(1 for p in lost.rglob("*") if p.is_file()) if lost.exists() else 0
        for p in sorted(lost.rglob("*"), reverse=True) if lost.exists() else []:
            p.unlink() if p.is_file() else p.rmdir()
        (lost / "records").mkdir(parents=True, exist_ok=True)  # the new server starts with an empty disk
        print(f"after {CASE}/{MODE}: total loss of the server, files lost from the server disk: {n} "
              f"(intent record in the bucket: {records.exists(key)})")
    elif CASE == "M3":
        try:
            records.delete(key)
            outcome = "deleted"
        except PermissionError as exc:
            outcome = f"refused ({exc})"
        print(f"after {CASE}/{MODE}: compromise tries to delete the intent record -> {outcome}; "
              f"record still there: {records.exists(key)}")
    elif CASE in ("M10", "M12"):
        (RP / "records" / key).unlink()
        print(f"after {CASE}/{MODE}: intent record expired (emulated: deleted): exists={records.exists(key)}")
    elif CASE == "M6":
        ids["B"] = make_member("B")
        save(ids)
        print(f"after {CASE}/{MODE}: B signs up after the restore: id={ids['B']['id']} (A had id={ids['A']['id']}), "
              f"same id={ids['B']['id'] == ids['A']['id']}")


def run_repurge(state_name: str):
    """The re-purge, with the variant's piece substituted for M6, M9, M10."""
    backup = (RP / "backup_name").read_text().strip()
    retention = RETENTION
    real_delete, real_step1 = repurge.delete_member, repurge.step1_delete_members
    if CASE == "M6" and VARIANT:
        def delete_by_id_only(user_id, created_at):
            with SessionLocal() as db:
                n = db.execute(delete(User).where(User.id == user_id).execution_options(synchronize_session=False)).rowcount
                db.commit()
            return n == 1
        repurge.delete_member = delete_by_id_only
    if CASE == "M9" and VARIANT:
        def step1_ignoring_db(*args):
            real_statuses = repurge.attempt_statuses
            repurge.attempt_statuses = lambda: {}
            try:
                return real_step1(*args)
            finally:
                repurge.attempt_statuses = real_statuses
        repurge.step1_delete_members = step1_ignoring_db
    if CASE == "M10" and VARIANT:
        retention = 10**9  # no age check
    try:
        return repurge.run(records, photos, backup, RP / state_name, retention, DELTA, SKEW)
    finally:
        repurge.delete_member, repurge.step1_delete_members = real_delete, real_step1


def verify() -> int:
    ids = load()
    a = ids["A"]
    state_name = "state-2.json" if (CASE == "M6" and "B" in ids) else "state.json"
    restored = {"A": present(a), "attempt": status(a.get("attempt"))}
    if "B" in ids:
        restored["B"] = present(ids["B"])
    try:
        report = run_repurge(state_name)
        refused = False
    except repurge.TooOld:
        report, refused = None, True
    final = {"A": present(a), "attempt": status(a.get("attempt"))}
    if "B" in ids:
        final["B"] = present(ids["B"])
    deleted = None if report is None else len(report.members_deleted)

    if CASE == "M6" and "B" not in ids:
        print(f"verify {CASE}/{MODE} (first restore): restored {restored} -> after re-purge {final}, "
              f"no matching member={0 if report is None else len(report.no_matching_member)}")
        return 0
    if CASE == "M6":
        violated, rule = not final["B"], "I2"
    elif CASE == "M9":
        violated, rule = not final["A"], "C"
    else:
        violated, rule = final["A"] and not refused, "I1"
    expect_violation = VARIANT
    if CASE == "M10" and not VARIANT:
        ok = refused and final["A"] == restored["A"]
        outcome = "re-purge REFUSED (backup too old), nothing deleted; the service must not start"
    elif CASE == "M12" and not VARIANT:
        ok = not violated and not restored["A"]
        outcome = f"{rule} holds"
    else:
        ok = violated == expect_violation
        outcome = f"{rule} {'VIOLATED' if violated else 'holds'}"
    print(f"{'PASS' if ok else 'FAIL'} {CASE} {'variant' if VARIANT else 'P'}: restored {restored} -> "
          f"after re-purge {final}; members deleted={deleted}; {outcome}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit({"start": start, "after": after, "verify": verify}[PHASE]() or 0)
