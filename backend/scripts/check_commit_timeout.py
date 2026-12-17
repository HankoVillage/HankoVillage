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
def find(label: str) -> None:
    """A measurement, not a pass/fail: what PostgreSQL did."""
    print("FIND " + label)


def agree(uid: int, aid) -> tuple[bool, str]:
    """Run the conditional cancel; then member and attempt must agree (deleted+done or kept+cancelled)."""
    after = cancel_attempt(aid, records) if aid else None
    member, status = state(uid, aid)
    ok = (not member and status == "done") or (member and status == "cancelled")
    return ok, f"cancel afterwards: {after}; final member={member}, {status}"


try:
    uid = make_member()
    elapsed, step, aid = run(uid, limited=False)
    ok, text_ = agree(uid, aid)
    check(step == "ok" and elapsed >= 2.0 and ok,
          f"K0 control, slow trigger at COMMIT, no limits: {step} in {elapsed:.3f} s; {text_}")

    uid = make_member()
    elapsed, step, aid = run(uid, limited=True)
    ok, text_ = agree(uid, aid)
    check(ok, f"K1 slow trigger at COMMIT, limited: {step} in {elapsed:.3f} s; {text_}")
    find(f"K1 statement_timeout ({t2_ms} ms) {'STOPPED' if elapsed < 1.0 else 'did NOT stop'} "
         f"the 2 s of deferred trigger work inside COMMIT ({elapsed:.3f} s)")
finally:
    admin("DROP TRIGGER IF EXISTS paper_a_slow_commit ON withdrawal_attempts")
    admin("DROP FUNCTION IF EXISTS paper_a_slow_commit()")


# ---- Synchronous replication to a missing standby: COMMIT commits locally, then waits.
def waiting_pids() -> list[int]:
    with engine.connect() as c:
        return list(c.execute(text(
            "SELECT pid FROM pg_stat_activity WHERE wait_event = 'SyncRep' AND pid <> pg_backend_pid()")).scalars())


def run_with_rescue(uid: int, limited: bool, rescue_after: float):
    """Run; from rescue_after seconds on, the test cancels every backend waiting for the standby."""
    rescued: list[int] = []
    finished = threading.Event()
    def rescue() -> None:
        if finished.wait(rescue_after):
            return
        while not finished.is_set():
            for pid in waiting_pids():
                rescued.append(pid)
                with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
                    c.execute(text("SELECT pg_cancel_backend(:p)"), {"p": pid})
            time.sleep(0.5)
    threading.Thread(target=rescue, daemon=True).start()
    try:
        return (*run(uid, limited), rescued)
    finally:
        finished.set()


uid_control, uid_limited = make_member(), make_member()
admin("ALTER SYSTEM SET synchronous_standby_names = 'paper_a_missing_standby'")
admin("SELECT pg_reload_conf()")
time.sleep(1)
try:
    elapsed_c, step_c, aid_c, rescued_c = run_with_rescue(uid_control, limited=False, rescue_after=3.0)
    elapsed_l, step_l, aid_l, rescued_l = run_with_rescue(uid_limited, limited=True, rescue_after=10.0)
finally:
    admin("ALTER SYSTEM RESET synchronous_standby_names")
    admin("SELECT pg_reload_conf()")
    time.sleep(1)

ok, text_ = agree(uid_control, aid_c)
check(elapsed_c >= 3.0 and bool(rescued_c) and ok,
      f"K2 control, missing sync standby, no limits: {step_c} in {elapsed_c:.3f} s, "
      f"COMMIT waits the test had to cancel={len(rescued_c)}; {text_}")

ok, text_ = agree(uid_limited, aid_l)
check(ok, f"K3 missing sync standby, limited: {step_l} in {elapsed_l:.3f} s, "
          f"COMMIT waits the test had to cancel={len(rescued_l)}; {text_}")
find(f"K3 statement_timeout {'ENDED' if not rescued_l else 'did NOT end'} the wait for the "
     f"synchronous standby ({elapsed_l:.3f} s, cancelled by the test: {len(rescued_l)})")

failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed (FIND lines are measurements)")
sys.exit(1 if failed else 0)
