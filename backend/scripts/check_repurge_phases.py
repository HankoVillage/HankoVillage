"""Paper A, step 6: re-purge after a REAL backup and restore (driven by deploy/check_repurge.sh).

Throwaway test databases only. Records and photos are local folders under /rp (mounted from the
host so they survive between phases); social re-authentication is a stub.

  setup     (live DB, before the backup)  members M1..M6, M9, M10;
            M9: attempt cancelled in the DB, cancel record write failed  -> DB cancelled, no cancel record
            M10: T2 failed and the server stopped before cancelling      -> pending + intent record
  withdraw  (live DB, after the backup)
            M1 normal | M2 record write failed (cancelled + cancel record) | M3 committed, answer lost
            M4 T2 failed, DB cancel ok, cancel record write failed | M6 T2 failed, server stopped (pending)
            M10 its late T2 commits now (member deleted, attempt done)
            M7 signs up after the backup and withdraws normally
  verify    (restored DB) runs the re-purge: refused for a too old backup name, interrupted twice,
            a record unreadable on the first run (stops, nothing deleted),
            M1's and M10's records expiring between runs, run to the end, run again; then a new member gets M7's
            id (id reuse after restore) and a second re-purge must not delete that new member.
Expected after the re-purge: deleted M1 M3 M4 M6 M10 (M4 and M6 are E1: presumed commit),
kept M2 M5 M9 and the new member; M9 gets its cancel record; M10's attempt becomes done.
"""
import asyncio
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select, text

import app.routers.auth as auth
import app.withdrawal as withdrawal
import scripts.withdrawal_repurge as repurge
from app.db import SessionLocal
from app.models.pattern import Pattern
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.storage import LocalStorage
from app.withdrawal_records import cancel_key, intent_key

RP = Path("/rp")
IDS = RP / "ids.json"
records = LocalStorage(str(RP / "records"))
photos = LocalStorage(str(RP / "photos"))
auth.get_records_storage = lambda: records
auth.get_private_storage = lambda: photos
auth.VERIFIERS["kakao"] = lambda token, max_age: token

RETENTION, DELTA, SKEW = 17 * 24 * 3600, 300, 600


def load_ids() -> dict:
    return json.loads(IDS.read_text()) if IDS.exists() else {}


def save_ids(ids: dict) -> None:
    IDS.write_text(json.dumps(ids, indent=1))


def make_member(tag: str) -> dict:
    pid = f"rp-{uuid.uuid4().hex}"
    key = f"yarn/{tag}-{uuid.uuid4().hex}.jpg"
    with SessionLocal() as db:
        user = User(nickname=f"r{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="y", label_image_key=key))
        db.commit()
        info = {"id": user.id, "created_at": user.created_at.isoformat(), "pid": pid}
    photos.put(key, b"x", "image/jpeg")
    photos.put(thumb_key(key), b"x", "image/jpeg")
    return info


def attempts() -> set:
    with SessionLocal() as db:
        return set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())


def withdraw(member: dict, commit_fail: str | None = None, record_fail: bool = False,
             cancel_record_fail: bool = False, run_background: bool = True) -> str | None:
    """Call the real endpoint with injected failures; return the new attempt id."""
    before = attempts()
    real_put, real_wca, real_account = records.put_new, withdrawal.write_cancel_if_absent, auth.withdraw_account
    if record_fail:
        records.put_new = lambda k, d, c: (_ for _ in ()).throw(OSError("injected")) if k.endswith(".json") else real_put(k, d, c)
    if cancel_record_fail:
        withdrawal.write_cancel_if_absent = lambda *a, **k: (_ for _ in ()).throw(OSError("injected"))
    if commit_fail:
        def wrapped(db, user_id, recs):
            real_commit, calls = db.commit, {"n": 0}
            def commit():
                calls["n"] += 1
                if calls["n"] == 2:
                    if commit_fail == "after":
                        real_commit()
                    raise RuntimeError("injected commit failure")
                return real_commit()
            db.commit = commit
            return real_account(db, user_id, recs)
        auth.withdraw_account = wrapped
    db = SessionLocal()
    try:
        response = auth.withdraw(auth.WithdrawalRequest(token=member["pid"]), user=db.get(User, member["id"]), db=db)
    finally:
        db.close()
        auth.withdraw_account = real_account
        records.put_new = real_put
    try:
        if run_background and response.background is not None:
            asyncio.run(response.background())
    finally:
        withdrawal.write_cancel_if_absent = real_wca
    new = attempts() - before
    return str(new.pop()) if len(new) == 1 else None


def setup() -> None:
    ids = {name: make_member(name) for name in ["M1", "M2", "M3", "M4", "M5", "M6", "M9", "M10"]}
    ids["M9"]["attempt"] = withdraw(ids["M9"], commit_fail="before", cancel_record_fail=True)
    ids["M10"]["attempt"] = withdraw(ids["M10"], commit_fail="before", run_background=False)
    save_ids(ids)
    print("setup done:", {k: v.get("attempt") for k, v in ids.items()})


def after_backup() -> None:
    ids = load_ids()
    ids["M1"]["attempt"] = withdraw(ids["M1"])
    ids["M2"]["attempt"] = withdraw(ids["M2"], record_fail=True)
    ids["M3"]["attempt"] = withdraw(ids["M3"], commit_fail="after")
    ids["M4"]["attempt"] = withdraw(ids["M4"], commit_fail="before", cancel_record_fail=True)
    ids["M6"]["attempt"] = withdraw(ids["M6"], commit_fail="before", run_background=False)
    with SessionLocal() as db:  # M10: the late T2 commits after the backup
        db.execute(text("DELETE FROM users WHERE id = :id"), {"id": ids["M10"]["id"]})
        db.execute(text("UPDATE withdrawal_attempts SET status = 'done' WHERE attempt_id = :a AND status = 'pending'"),
                   {"a": ids["M10"]["attempt"]})
        db.commit()
    ids["M7"] = make_member("M7")
    ids["M7"]["attempt"] = withdraw(ids["M7"])
    save_ids(ids)
    with SessionLocal() as db:
        live = dict(db.execute(select(WithdrawalAttempt.attempt_id, WithdrawalAttempt.status)).all())
    print("withdraw done:", {k: (v.get("attempt"), live.get(uuid.UUID(v["attempt"])) if v.get("attempt") else None)
                             for k, v in ids.items()})


results: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def present(member: dict) -> bool:
    with SessionLocal() as db:
        return db.scalars(select(User.id).where(
            User.id == member["id"], User.created_at == datetime.fromisoformat(member["created_at"]))).first() is not None


def status(attempt: str | None) -> str | None:
    if attempt is None:
        return None
    with SessionLocal() as db:
        a = db.get(WithdrawalAttempt, uuid.UUID(attempt))
        return None if a is None else a.status


def run(state: Path, backup: str):
    return repurge.run(records, photos, backup, state, RETENTION, DELTA, SKEW)


def verify() -> int:
    ids = load_ids()
    backup = (RP / "backup_name").read_text().strip()
    names = ["M1", "M2", "M3", "M4", "M5", "M6", "M7", "M9", "M10"]
    start = {n: present(ids[n]) for n in names}
    check(all(start[n] for n in names if n != "M7") and not start["M7"],
          f"0 restored DB has every member from before the backup, not M7: {start}")

    # Refused: a name 17 days old (beyond retention - DELTA - epsilon).
    old = "daily-" + (datetime.now(timezone.utc) - timedelta(days=17)).strftime("%Y%m%dT%H%M%SZ") + ".dump"
    try:
        run(RP / "state-old.json", old)
        check(False, "1 too old backup refused")
    except repurge.TooOld:
        check({n: present(ids[n]) for n in names} == start, "1 too old backup refused, nothing deleted")

    state = RP / "state.json"
    # A listed record cannot be read: stop before saving or deleting anything.
    real_get, blocked = records.get, intent_key(uuid.UUID(ids["M1"]["attempt"]))
    records.get = lambda k: None if k == blocked else real_get(k)
    try:
        run(state, backup)
        check(False, "1b unreadable record stops the re-purge")
    except repurge.IntentUnreadable:
        check({n: present(ids[n]) for n in names} == start and not state.exists(),
              "1b unreadable record stops the re-purge, nothing saved or deleted")
    finally:
        records.get = real_get

    # Run 1: interrupted after the first member deletion.
    real_delete, calls = repurge.delete_member, {"n": 0}
    def delete_then_stop(*args):
        if calls["n"] >= 1:
            raise RuntimeError("injected stop in step 1")
        deleted = real_delete(*args)
        calls["n"] += deleted  # stop after the first member actually deleted
        return deleted
    repurge.delete_member = delete_then_stop
    try:
        run(state, backup)
    except RuntimeError:
        pass
    repurge.delete_member = real_delete
    gone = [n for n in names if start[n] and not present(ids[n])]
    check(state.exists() and len(gone) == 1, f"2 run 1 stopped in step 1: list saved={state.exists()} deleted so far={gone}")

    # Every intent record of a member still waiting for deletion expires between the runs:
    # the saved contents must be enough to delete them (real files gone, not simulated reads).
    waiting = [n for n in ("M1", "M3", "M4", "M6", "M10") if present(ids[n])]
    for n in waiting:
        (RP / "records" / intent_key(uuid.UUID(ids[n]["attempt"]))).unlink()
    check(len(waiting) == 4, f"2 records expired before the re-run for {waiting}")

    # Run 2: step 1 completes, stopped before step 2.
    real_step2 = repurge.step2_settle_pending
    repurge.step2_settle_pending = lambda *a: (_ for _ in ()).throw(RuntimeError("injected stop before step 2"))
    try:
        run(state, backup)
    except RuntimeError:
        pass
    repurge.step2_settle_pending = real_step2
    # Run 3: to the end, with the saved list.
    r3 = run(state, backup)
    final = {n: present(ids[n]) for n in names}
    expect = {"M1": False, "M2": True, "M3": False, "M4": False, "M5": True, "M6": False, "M7": False, "M9": True, "M10": False}
    check(final == expect, f"3 members after re-purge: {final}")
    check(r3.reused_saved_list and status(ids["M10"]["attempt"]) == "done",
          f"3 saved list reused={r3.reused_saved_list}; M10 settled {status(ids['M10']['attempt'])} although its record is gone now")
    check(status(ids["M9"]["attempt"]) == "cancelled" and records.exists(cancel_key(uuid.UUID(ids["M9"]["attempt"]))),
          f"3 M9 kept cancelled and its cancel record written: {status(ids['M9']['attempt'])}")
    check(ids["M7"]["attempt"] in r3.no_matching_member, "3 M7 (signed up after the backup) reported as no matching member")
    check(not r3.anomalies, f"3 no anomalies {r3.anomalies}")

    # Run 4: again, nothing changes.
    r4 = run(state, backup)
    check(not r4.members_deleted and not r4.settled_done and not r4.settled_cancelled and not r4.cancel_records_written
          and {n: present(ids[n]) for n in names} == final, "4 running again changes nothing")

    # Id reuse after restore: a new member gets M7's id (the sequence went back with the restore).
    m8 = make_member("M8")
    check(m8["id"] == ids["M7"]["id"], f"5 id reuse after restore: new member id={m8['id']}, M7 had id={ids['M7']['id']}")
    # A later restore + re-purge with M7's record still there must not delete the new member.
    r5 = run(RP / "state-2.json", backup)
    check(present(m8) and ids["M7"]["attempt"] in r5.no_matching_member,
          f"5 second re-purge keeps the new member with M7's id: present={present(m8)}")

    failed = [label for ok, label in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    phase = sys.argv[1]
    if phase == "setup":
        setup()
    elif phase == "withdraw":
        after_backup()
    elif phase == "verify":
        sys.exit(verify())
    else:
        sys.exit("phase must be setup, withdraw or verify")
