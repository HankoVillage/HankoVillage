"""State-transition model of withdrawal protocol P (paper A, Table 1 and Table 2).

Breadth-first search over every reachable state of a finite model:
one member A, one withdrawal attempt, at most 2 backups and 2 restores,
plus member B who can sign up with the same member number after a restore.
After each completed re-purge the invariants I1, I2, C and the reported case E1 are judged.

Run:  python3 model.py            Table 1 rows, shortest counterexamples, E1 causes
      python3 model.py --detail M4   one target with the full shortest paths
"""
import sys
from collections import deque
from dataclasses import dataclass, replace
from typing import Optional


@dataclass(frozen=True)
class Snap:
    """One backup: the DB copy at that moment and which records already existed in the bucket."""
    a: bool                 # member A row is in the copy
    b: bool                 # member B row is in the copy
    attempt: Optional[str]  # attempt row: None, "pending", "done", "cancelled"
    seq_used: bool          # member number 1 was already used at snapshot time (number reuse after restore)
    intent_before: bool     # the intent record had been written before the snapshot (even if expired later)
    cancel_before: bool     # the cancel record had been written before the snapshot
    t2_before: bool         # T2 (the withdrawal transaction) had committed before the snapshot
    old_attempt: bool       # at snapshot time the attempt was older than Δ (snapshot check, section 2.2)


@dataclass(frozen=True)
class State:
    # ---- what exists in the real system ----
    a: bool = False                # member A (number 1, signed up at t0) is in the DB
    b: bool = False                # member B (number 1, signed up at t1) is in the DB
    seq_used: bool = False         # member number 1 was already used (sequence state)
    attempt: Optional[str] = None  # attempt row in the DB
    intent: str = "none"           # intent record: none / present / expired / deleted
    cancel: str = "none"           # cancel record: none / present / expired / deleted
    phase: str = "idle"            # where the API is in the withdrawal
    server: str = "up"             # up / lost (server loss, before restore)
    snaps: tuple = ()              # backups taken so far (a restore picks one of them)
    rsnap: Optional[Snap] = None   # backup used by the last restore
    age: Optional[str] = None      # age of that backup: young / old (old = re-purge must refuse)
    rx: str = "none"               # re-purge: none / needed / user_done / cleanup / done / aborted
    seen_intent: bool = False      # re-purge step 1 saw the intent record in the listing it saved
    seen_cancel: bool = False      # re-purge step 1 saw the cancel record in the listing it saved
    read_done: bool = False        # re-purge already read and saved the listing for this restore
    # ---- model only (for judging; not in the real system) ----
    t1_committed: bool = False     # the attempt row has ever been committed (I2)
    t2_committed: bool = False     # T2 has actually committed (I1, E1)
    delta: bool = False            # Δ has passed since the attempt was created
    restores: int = 0              # number of restores so far (bounds the search)
    rx_deleted_a: bool = False     # this restore's re-purge deleted A
    rx_deleted_b: bool = False     # this restore's re-purge deleted B
    cancel_committed: bool = False # a DB cancel was committed while serving (E1 cause)


def show(s: State) -> str:
    """One-line view of a state, for reading paths."""
    db = f"A={'O' if s.a else '-'} B={'O' if s.b else '-'} attempt={s.attempt}"
    rec = f"intent={s.intent} cancel={s.cancel}"
    return f"[{db} | {rec} | phase={s.phase} server={s.server} repurge={s.rx}]"


MAX_BACKUPS = 2
MAX_RESTORES = 2
IN_FLIGHT = ("t1", "intent_ok", "fail", "cancel_db", "t2_done", "cancel_rec", "committing")   # API still working
RECOVERING = ("needed", "user_done", "cleanup")                                              # re-purge in progress

# P and the variants that each remove one mechanism (Table 1). M is the target being explored.
VARIANTS = {
    "P":   "proposed protocol",
    "M1":  "intent record written after T2",
    "M2":  "records on the server disk (lost with the server)",
    "M3":  "no retention rule (a compromised server can delete records)",
    "M4":  "no conditional update (status overwritten without the pending condition)",
    "M5":  "cancel record written before the DB cancel commits",
    "M6":  "re-purge matches the member number only",
    "M9":  "re-purge ignores the attempt status in the restored DB",
    "M10": "no backup age check",
    "M12": "no backup snapshot check",
}
M = "P"


def serving(s: State) -> bool:
    """API, cleanup script and backup timer run only when the server is up and no re-purge is pending."""
    return s.server == "up" and s.rx in ("none", "done")


def intent_protected(s: State, sn: Snap) -> bool:
    """If backup sn is young, the retention rule guarantees this intent record has not expired (section 2.2):
    it was written after the snapshot, or T2 committed after the snapshot while the attempt was younger than Δ
    (then the record was written after snapshot time − Δ)."""
    if s.intent == "none":
        return False
    written_after = not sn.intent_before
    committed_after_young = s.t2_committed and not sn.t2_before and not sn.old_attempt
    return written_after or committed_after_young


def cancel_protected(s: State, sn: Snap) -> bool:
    """If backup sn is young, a cancel record written after the snapshot has not expired."""
    return s.cancel != "none" and not sn.cancel_before


def young_possible(s: State, sn: Snap) -> bool:
    """Backup sn can be restored as young only if no record it protects has expired by time.
    (M3's deletion by a compromise is not time and does not block young.)"""
    intent_ok = not (intent_protected(s, sn) and s.intent == "expired")
    cancel_ok = not (cancel_protected(s, sn) and s.cancel == "expired")
    return intent_ok and cancel_ok


def successors(s: State) -> list[tuple[str, State]]:
    """Every event possible in state s and the state after it, for target M."""
    out: list[tuple[str, State]] = []
    up = s.server == "up"

    def add(name: str, **changes) -> None:
        out.append((name, replace(s, **changes)))

    def t2() -> None:
        """T2 locks rows, deletes the member and updates pending -> done; its commit may finish late."""
        if s.attempt == "pending" or M == "M4":                 # M4: no pending condition
            add("T2 checks passed (committing)", phase="committing")
        add("T2 aborted", phase="fail")

    # ---- sign-up ----
    if serving(s) and s.restores == 0 and s.phase == "idle" and not s.a and not s.seq_used:
        add("A signs up", a=True, seq_used=True)
    if serving(s) and s.restores > 0 and not s.a and not s.b and not s.seq_used:
        add("B signs up", b=True, seq_used=True)                # the restored sequence hands out number 1 again

    # ---- withdrawal request (API) ----
    if serving(s) and s.phase == "idle" and s.a and s.attempt is None:
        add("T1 commit (pending)", phase="t1", attempt="pending", t1_committed=True)
    if up and s.phase == "t1":
        if M == "M1":                                             # M1: T2 first, intent record afterwards
            t2()
        else:
            add("intent record ok", phase="intent_ok", intent="present")
            add("intent record answer lost", phase="fail", intent="present")   # object exists, API sees failure
            add("intent record failed", phase="fail")
    if up and s.phase == "intent_ok":
        t2()
    if up and s.phase == "committing":                            # the attempt row stays locked until COMMIT ends
        done = dict(a=False, attempt="done", t2_committed=True)
        add("T2 commit done", phase="t2_done" if M == "M1" else "end", **done)
        add("T2 commit answer lost", phase="fail", **done)
        add("T2 commit failed", phase="fail")
        add("API stops, commit done", phase="end", **done)        # the DB finishes the commit without the API
        add("API stops, commit failed", phase="end")
    if up and s.phase == "t2_done":                               # M1 only: intent record after T2
        add("intent record ok", phase="end", intent="present")
        add("intent record failed", phase="end")
    if up and s.phase == "fail":
        if M == "M5":                                             # M5: cancel record first
            add("cancel record write (first)", phase="cancel_rec", cancel="present")
        elif M == "M4":                                           # M4: overwrite with cancelled unconditionally
            add("cancel commit (unconditional)", phase="cancel_db", attempt="cancelled", cancel_committed=True)
        elif s.attempt == "pending":
            add("conditional cancel commit", phase="cancel_db", attempt="cancelled", cancel_committed=True)
        else:
            add("conditional cancel 0 rows", phase="end")         # already done: nothing changes, no cancel record
    if up and s.phase == "cancel_db":
        add("cancel record write", phase="end", cancel="present")
    if up and s.phase == "cancel_rec":                            # M5 only
        if s.attempt == "pending":
            add("conditional cancel commit", phase="end", attempt="cancelled", cancel_committed=True)
        else:
            add("conditional cancel 0 rows", phase="end")

    # ---- time ----
    if s.t1_committed and not s.delta:
        add("Δ passes", delta=True)

    # ---- cleanup script (only while serving) ----
    if serving(s) and s.delta and s.attempt == "pending" and s.phase != "committing":   # locked row is skipped
        add("cleanup: conditional cancel", attempt="cancelled", cancel_committed=True)
    if serving(s) and s.attempt == "cancelled" and s.cancel == "none":
        add("cleanup: cancel record write", cancel="present")

    # ---- backup (with the snapshot check: a pending attempt older than Δ discards the dump) ----
    dump_rejected = M != "M12" and s.attempt == "pending" and s.delta
    if serving(s) and len(s.snaps) < MAX_BACKUPS and not dump_rejected:
        snap = Snap(s.a, s.b, s.attempt, s.seq_used, s.intent != "none", s.cancel != "none",
                    s.t2_committed, s.t1_committed and s.delta)
        add("backup", snaps=s.snaps + (snap,))

    # ---- failures ----
    if up and s.phase in IN_FLIGHT and s.phase != "committing":   # API stop during a commit is handled above
        add("API process stops", phase="end")                     # DB and bucket unchanged
    if up and s.snaps and s.restores < MAX_RESTORES:
        phase = "end" if s.phase in IN_FLIGHT else s.phase
        lost = dict(intent="none", cancel="none") if M == "M2" else {}   # M2: records go with the server disk
        add("server loss", server="lost", phase=phase,
            a=False, b=False, attempt=None, seq_used=False, **lost)
    if M == "M3" and up:                                          # M3: no retention rule, a compromise can delete
        if s.intent == "present":
            add("compromise: intent record deleted", intent="deleted")
        if s.cancel == "present":
            add("compromise: cancel record deleted", cancel="deleted")

    # ---- restore (any backup, also in the middle of a re-purge) ----
    if s.restores < MAX_RESTORES:
        phase = "end" if s.phase in IN_FLIGHT else s.phase        # the API is stopped for a restore
        for i, sn in enumerate(s.snaps):
            for age in ("young", "old"):
                if age == "young" and not young_possible(s, sn):
                    continue
                add(f"restore(S{i + 1},{age})", server="up", a=sn.a, b=sn.b, attempt=sn.attempt,
                    seq_used=sn.seq_used, rsnap=sn, age=age, rx="needed", phase=phase,
                    seen_intent=False, seen_cancel=False, read_done=False, restores=s.restores + 1,
                    rx_deleted_a=False, rx_deleted_b=False)

    # ---- record expiry (any time, except records a young restore protects during its re-purge) ----
    guarding = s.rx in RECOVERING and s.age == "young"
    if s.intent == "present" and not (guarding and intent_protected(s, s.rsnap)):
        add("intent record expires", intent="expired")
    # same retention and written later than the intent record: expires only after it
    if s.cancel == "present" and s.intent != "present" and not (guarding and cancel_protected(s, s.rsnap)):
        add("cancel record expires", cancel="expired")

    # ---- re-purge (section 2.3) ----
    if up and s.rx == "needed":
        if s.age == "old" and M != "M10":                         # M10: no age check, goes on
            add("re-purge refused (old backup)", rx="aborted")
        else:
            if s.read_done:                         # a rerun reuses the listing saved the first time
                seen_i, seen_c = s.seen_intent, s.seen_cancel
            else:                                   # first run for this restore: read and save the listing now
                seen_i, seen_c = s.intent == "present", s.cancel == "present"
            rule = seen_i and not seen_c and (s.attempt != "cancelled" or M == "M9")   # M9: ignores the status
            hit_a = s.a and rule                    # (number, sign-up time) matches A
            hit_b = M == "M6" and s.b and rule      # M6: number only, so B with the same number matches too
            add("re-purge 1: delete member", rx="user_done", a=s.a and not hit_a, b=s.b and not hit_b,
                seen_intent=seen_i, seen_cancel=seen_c, read_done=True,
                rx_deleted_a=s.rx_deleted_a or hit_a, rx_deleted_b=s.rx_deleted_b or hit_b)
    if up and s.rx == "user_done":
        attempt = s.attempt
        if attempt == "pending":                    # settle from what step 1 read (presumed commit)
            attempt = "done" if (s.seen_intent and not s.seen_cancel) else "cancelled"
        add("re-purge 2: settle attempt", rx="cleanup", attempt=attempt)
    if up and s.rx == "cleanup":
        cancel = "present" if (s.attempt == "cancelled" and s.cancel == "none") else s.cancel
        add("re-purge 3: add cancel record", rx="done", cancel=cancel)
    if up and s.rx in ("user_done", "cleanup"):
        add("re-purge interrupted (rerun)", rx="needed")

    return out


REPURGE = ["re-purge 1: delete member", "re-purge 2: settle attempt", "re-purge 3: add cancel record"]


def bfs(start: State = State()):
    """Visit every reachable state once, breadth first. parent[t] = (previous state, event).
    The first path found to a state is a shortest one (fewest events)."""
    parent: dict = {start: None}
    order: list = []
    edges = 0
    queue = deque([start])
    while queue:
        s = queue.popleft()
        order.append(s)
        for name, t in successors(s):
            edges += 1
            if t not in parent:
                parent[t] = (s, name)
                queue.append(t)
    return parent, order, edges


def path_to(parent: dict, t: State) -> list:
    """Events from the start state to t."""
    steps = []
    while parent[t] is not None:
        s, name = parent[t]
        steps.append((name, t))
        t = s
    return steps[::-1]


def line(steps: list) -> str:
    return " -> ".join(name for name, _ in steps)


def cancel_evidence(s: State) -> bool:
    """Cancel evidence visible at restore: the restored attempt is cancelled, or re-purge saw the cancel record."""
    return (s.rsnap is not None and s.rsnap.attempt == "cancelled") or s.seen_cancel


def verdicts(s: State) -> dict:
    """Judge a state right after a completed re-purge. True means the case happened."""
    if s.rx != "done" or s.server != "up":
        return {}
    return {
        "I1": s.t2_committed and s.a,
        "I2": s.rx_deleted_b or (s.rx_deleted_a and not s.t1_committed),
        "C": s.rx_deleted_a and cancel_evidence(s),
        "E1": s.rx_deleted_a and s.t1_committed and not s.t2_committed and not cancel_evidence(s),
    }


SYSTEM_FIELDS = ("a", "b", "attempt", "cancel", "rx")


def repurge_idempotent(s: State) -> bool:
    """From a state right after a young restore: does an interrupted and rerun re-purge end the same?"""
    def go(st, names):
        for n in names:
            st = dict(successors(st))[n]
        return tuple(getattr(st, f) for f in SYSTEM_FIELDS)
    rerun = "re-purge interrupted (rerun)"
    straight = go(s, REPURGE)
    return straight == go(s, REPURGE[:1] + [rerun] + REPURGE) == go(s, REPURGE[:2] + [rerun] + REPURGE)


KEYS = ("I1", "I2", "C", "E1")


def explore(m: str):
    """Explore target m and count the judged cases."""
    global M
    M = m
    parent, order, edges = bfs()
    judged = [s for s in order if verdicts(s)]
    counts = {k: sum(1 for s in judged if verdicts(s)[k]) for k in KEYS}
    starts = [s for s in order if s.rx == "needed" and s.age == "young" and s.server == "up"]
    counts["not idempotent"] = sum(1 for s in starts if not repurge_idempotent(s))
    counts["refused"] = sum(1 for s in order if s.rx == "aborted")
    return parent, order, edges, judged, counts


def e1_causes(parent: dict, order: list) -> list:
    """Group E1 states by cause = (attempt in the restored backup, DB cancel committed while serving).
    The representative path is the shortest state of that cause."""
    groups: dict = {}
    for s in order:
        if verdicts(s).get("E1"):
            key = (s.rsnap.attempt, s.cancel_committed)
            if key not in groups:
                groups[key] = [path_to(parent, s), 0]
            groups[key][1] += 1
    return list(groups.items())


def print_table() -> None:
    print(f"{'target':<6} {'states':>7} {'edges':>8} {'I1':>5} {'I2':>5} {'C':>5} {'E1':>5} "
          f"{'refused':>8} {'not idem':>8}  removed mechanism")
    found = {}
    for m, desc in VARIANTS.items():
        parent, order, edges, judged, c = explore(m)
        found[m] = (parent, order, judged)
        print(f"{m:<6} {len(order):>7} {edges:>8} {c['I1']:>5} {c['I2']:>5} {c['C']:>5} {c['E1']:>5} "
              f"{c['refused']:>8} {c['not idempotent']:>8}  {'-' if m == 'P' else desc}", flush=True)
    print("\nShortest counterexamples (Table 2)")
    for m in VARIANTS:
        parent, order, judged = found[m]
        for key in ("I1", "I2", "C"):
            hit = next((s for s in judged if verdicts(s)[key]), None)
            if hit:
                steps = path_to(parent, hit)
                print(f"  {m} {key} ({len(steps)} events): {line(steps)}")
    global M
    M = "P"
    parent, order, _ = found["P"]
    print("\nE1 causes of P (attempt in restored backup, DB cancel committed while serving)")
    for (attempt, cc), (steps, n) in e1_causes(parent, order):
        print(f"  ({attempt}, {cc}): {n} states, shortest: {line(steps)}")


if __name__ == "__main__":
    if "--detail" in sys.argv:
        m = sys.argv[sys.argv.index("--detail") + 1]
        parent, order, edges, judged, c = explore(m)
        print(f"[{m}] {VARIANTS[m]} / states {len(order)} / edges {edges} / {c}")
        for key in KEYS:
            hit = next((s for s in judged if verdicts(s)[key]), None)
            if hit:
                print(f"  shortest {key}:")
                for name, st in path_to(parent, hit):
                    print(f"    {name:<36} -> {show(st)}")
        sys.exit()
    print_table()
