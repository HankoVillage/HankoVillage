"""Paper A, step 10: does statement_timeout also limit COMMIT? Measured on PostgreSQL 16.

THROWAWAY database only: it adds a trigger and changes synchronous_standby_names (ALTER SYSTEM,
reset at the end). Needs a superuser. Records go to a temporary local folder.

  python -m scripts.check_commit_timeout

Two ways to make COMMIT slow, each with a control run without the statement limits:
  K0/K1  a deferred constraint trigger sleeps 2 s at COMMIT of T2
         control: COMMIT takes >= 2 s and the withdrawal succeeds
         limited: COMMIT is stopped near the T2 limit; nothing committed, the cancel cancels
  K2/K3  synchronous replication to a standby that does not exist: COMMIT waits forever after
         committing locally (the "committed, answer late" case of the paper)
         control: still waiting after 3 s (stopped by the test with pg_cancel_backend)
         limited: the wait ends near the limit; whatever the app saw, the attempt and the
         member agree (done and deleted, or the cancel changes 0 rows)
Exit code 0 only if every check passed.
"""
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import text

import app.withdrawal as withdrawal
from app.config import settings
from app.db import SessionLocal, engine
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.storage import LocalStorage
from app.withdrawal import WithdrawalFailed, cancel_attempt, withdraw_account

records = LocalStorage(tempfile.mkdtemp(prefix="records-"))
results: list[tuple[bool, str]] = []
t2_ms = settings.withdrawal_t2_budget_ms // withdrawal.STATEMENTS_T2
real_limit = withdrawal.limit_statements


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def admin(sql: str) -> None:
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text(sql))


def make_member() -> int:
    with SessionLocal() as db:
        user = User(nickname=f"k{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=f"commit-{uuid.uuid4().hex}",
                    profile_image_key=f"profile/k-{uuid.uuid4().hex}.jpg", terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="yarn", label_image_key=f"yarn/k-{uuid.uuid4().hex}.jpg"))
        db.commit()
        return user.id


def run(uid: int, limited: bool) -> tuple[float, str, uuid.UUID | None]:
    withdrawal.limit_statements = real_limit if limited else (lambda *a, **k: 0)
    t = time.monotonic()
    try:
        with SessionLocal() as db:
            try:
                done = withdraw_account(db, uid, records)
                return time.monotonic() - t, "ok", done.attempt_id
            except WithdrawalFailed as exc:
                return time.monotonic() - t, exc.step, exc.attempt_id
    finally:
        withdrawal.limit_statements = real_limit


def state(uid: int, aid) -> tuple[bool, str | None]:
    with SessionLocal() as db:
        att = db.get(WithdrawalAttempt, aid) if aid else None
        return db.get(User, uid) is not None, att.status if att else None


print(f"T2 limit: statement_timeout {t2_ms} ms per statement (COMMIT included)")

# ---- Deferred trigger: 2 s of work inside COMMIT of T2.
admin("""CREATE OR REPLACE FUNCTION paper_a_slow_commit() RETURNS trigger LANGUAGE plpgsql AS
         $$ BEGIN PERFORM pg_sleep(2); RETURN NULL; END $$""")
admin("""CREATE CONSTRAINT TRIGGER paper_a_slow_commit AFTER UPDATE ON withdrawal_attempts
         DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'done')
         EXECUTE FUNCTION paper_a_slow_commit()""")
try:
    uid = make_member()
    elapsed, step, aid = run(uid, limited=False)
    member, status = state(uid, aid)
    check(step == "ok" and elapsed >= 2.0 and not member and status == "done",
          f"K0 control, slow trigger at COMMIT, no limits: {step} in {elapsed:.3f} s, member={member}, {status}")

    uid = make_member()
    elapsed, step, aid = run(uid, limited=True)
    member, status = state(uid, aid)
    after = cancel_attempt(aid, records) if aid else None
    check(step == "t2" and elapsed < 1.0 and member and status == "pending" and after == "cancelled",
          f"K1 slow trigger at COMMIT, limited: stopped at {step} in {elapsed:.3f} s, member kept={member}, "
          f"attempt {status} -> cancel: {after}")
finally:
    admin("DROP TRIGGER IF EXISTS paper_a_slow_commit ON withdrawal_attempts")
    admin("DROP FUNCTION IF EXISTS paper_a_slow_commit()")


# ---- Synchronous replication to a missing standby: COMMIT commits locally, then waits.
def waiting_pids() -> list[int]:
    with engine.connect() as c:
        return list(c.execute(text(
            "SELECT pid FROM pg_stat_activity WHERE wait_event = 'SyncRep' AND pid <> pg_backend_pid()")).scalars())

uid_control, uid_limited = make_member(), make_member()
admin("ALTER SYSTEM SET synchronous_standby_names = 'paper_a_missing_standby'")
admin("SELECT pg_reload_conf()")
time.sleep(1)
try:
    # Control: no limits. From 3 s on, cancel every waiting backend (T1 and T2 both wait) so the
    # test can go on; the first look at 3 s shows whether the COMMIT was still waiting.
    canceller_saw: list = []
    finished = threading.Event()
    def cancel_from(seconds: float) -> None:
        time.sleep(seconds)
        while not finished.is_set():
            pids = waiting_pids()
            canceller_saw.append(pids)
            for pid in pids:
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
                    c.execute(text("SELECT pg_cancel_backend(:p)"), {"p": pid})
            time.sleep(0.5)
    threading.Thread(target=cancel_from, args=(3.0,), daemon=True).start()
    try:
        elapsed_c, step_c, aid_c = run(uid_control, limited=False)
    finally:
        finished.set()

    elapsed_l, step_l, aid_l = run(uid_limited, limited=True)
finally:
    admin("ALTER SYSTEM RESET synchronous_standby_names")
    admin("SELECT pg_reload_conf()")
    time.sleep(1)

member, status = state(uid_control, aid_c)
check(elapsed_c >= 3.0 and bool(canceller_saw and canceller_saw[0]),
      f"K2 control, missing sync standby, no limits: still waiting at 3 s (waiting backends {canceller_saw[0] if canceller_saw else []}), "
      f"ended after cancel at {elapsed_c:.3f} s as {step_c}; member={member}, {status}")

member, status = state(uid_limited, aid_l)
after = cancel_attempt(aid_l, records) if aid_l else None
member_after, status_after = state(uid_limited, aid_l)
agree = (not member_after and status_after == "done") or (member_after and status_after == "cancelled")
check(elapsed_l < 2.5 and agree and (step_l == "ok" or after in ("not_pending", "cancelled")),
      f"K3 missing sync standby, limited: ended in {elapsed_l:.3f} s as {step_l}; "
      f"member={member}, {status}; cancel afterwards: {after}; final member={member_after}, {status_after}")

failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
