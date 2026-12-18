"""Model of protocol P with N withdrawal attempts (paper A, section 3.2: "2 attempts").

Same events and rules as model.py, with the attempt fields turned into per-attempt tuples.
Check: with N=1 every row equals model.py.
Run:  python3 model_n.py 1        all targets, N=1 (compare with model.py)
      python3 model_n.py 2 P      P with 2 attempts (about 11 minutes, about 1.8 GB)
"""
import sys
from collections import deque
from dataclasses import dataclass, replace
from typing import Optional

N = int(sys.argv[1]) if len(sys.argv) > 1 else 2   # number of withdrawal attempts (A asks again after a failure)


def put(t: tuple, i: int, v) -> tuple:
    """New tuple: t with item i replaced by v."""
    return t[:i] + (v,) + t[i + 1:]


@dataclass(frozen=True)
class Snap:
    a: bool
    b: bool
    seq_used: bool
    attempt: tuple          # per attempt: attempt row status
    intent_before: tuple    # per attempt: intent record written before the snapshot
    cancel_before: tuple
    t2_before: tuple
    old_attempt: tuple      # per attempt: older than Δ at snapshot time (snapshot check)


@dataclass(frozen=True)
class State:
    a: bool = False
    b: bool = False
    seq_used: bool = False
    attempt: tuple = (None,) * N
    intent: tuple = ("none",) * N
    cancel: tuple = ("none",) * N
    phase: str = "idle"
    cur: int = -1                   # attempt the API is handling (last started); -1 = none yet
    server: str = "up"
    snaps: tuple = ()
    rsnap: Optional[Snap] = None
    age: Optional[str] = None
    rx: str = "none"
    seen_intent: tuple = (False,) * N
    seen_cancel: tuple = (False,) * N
    read_done: bool = False
    # ---- model only ----
    t1: tuple = (False,) * N        # per attempt: t1_committed
    t2: tuple = (False,) * N        # per attempt: t2_committed
    delta: tuple = (False,) * N
    cc: tuple = (False,) * N        # per attempt: cancel_committed
    restores: int = 0
    rx_deleted_a: bool = False
    rx_deleted_b: bool = False


def show(s: State) -> str:
    db = f"A={'O' if s.a else '-'} B={'O' if s.b else '-'} attempt={list(s.attempt)}"
    rec = f"intent={list(s.intent)} cancel={list(s.cancel)}"
    return f"[{db} | {rec} | phase={s.phase}#{s.cur + 1} server={s.server} repurge={s.rx}]"


MAX_BACKUPS = 2
MAX_RESTORES = 2
IN_FLIGHT = ("t1", "intent_ok", "fail", "cancel_db", "t2_done", "cancel_rec", "committing")
RECOVERING = ("needed", "user_done", "cleanup")
VARIANTS = {
    "P": "proposed protocol", "M1": "intent record written after T2",
    "M2": "records on the server disk (lost with the server)",
    "M3": "no retention rule (a compromised server can delete records)",
    "M4": "no conditional update (status overwritten without the pending condition)",
    "M5": "cancel record written before the DB cancel commits", "M6": "re-purge matches the member number only",
    "M9": "re-purge ignores the attempt status in the restored DB", "M10": "no backup age check",
    "M12": "no backup snapshot check",
}
M = "P"
R = range(N)


def serving(s: State) -> bool:
    return s.server == "up" and s.rx in ("none", "done")


def intent_protected(s: State, sn: Snap, i: int) -> bool:
    if s.intent[i] == "none":
        return False
    # written after the snapshot, or T2 committed after it while the attempt was younger than Δ
    return (not sn.intent_before[i]) or (s.t2[i] and not sn.t2_before[i] and not sn.old_attempt[i])


def cancel_protected(s: State, sn: Snap, i: int) -> bool:
    return s.cancel[i] != "none" and not sn.cancel_before[i]


def young_possible(s: State, sn: Snap) -> bool:
    return all(not (intent_protected(s, sn, i) and s.intent[i] == "expired")
               and not (cancel_protected(s, sn, i) and s.cancel[i] == "expired") for i in R)


def successors(s: State) -> list:
    out = []
    up = s.server == "up"
    i = s.cur

    def add(name: str, **ch) -> None:
        out.append((name, replace(s, **ch)))

    def t2() -> None:
        if s.attempt[i] == "pending" or M == "M4":
            add(f"T2#{i+1} checks passed (committing)", phase="committing")
        add(f"T2#{i+1} aborted", phase="fail")

    # ---- sign-up ----
    if serving(s) and s.restores == 0 and s.phase == "idle" and not s.a and not s.seq_used:
        add("A signs up", a=True, seq_used=True)
    if serving(s) and s.restores > 0 and not s.a and not s.b and not s.seq_used:
        add("B signs up", b=True, seq_used=True)

    # ---- withdrawal request: the first from idle, the next after the API finished the previous one (end) ----
    k = s.cur + 1
    if serving(s) and s.a and k < N and ((k == 0 and s.phase == "idle") or (k > 0 and s.phase == "end")):
        add(f"T1#{k+1} commit (pending)", phase="t1", cur=k,
            attempt=put(s.attempt, k, "pending"), t1=put(s.t1, k, True))
    if up and s.phase == "t1":
        if M == "M1":
            t2()
        else:
            add(f"intent#{i+1} ok", phase="intent_ok", intent=put(s.intent, i, "present"))
            add(f"intent#{i+1} answer lost", phase="fail", intent=put(s.intent, i, "present"))
            add(f"intent#{i+1} failed", phase="fail")
    if up and s.phase == "intent_ok":
        t2()
    if up and s.phase == "committing":
        done = dict(a=False, attempt=put(s.attempt, i, "done"), t2=put(s.t2, i, True))
        add(f"T2#{i+1} commit done", phase="t2_done" if M == "M1" else "end", **done)
        add(f"T2#{i+1} commit answer lost", phase="fail", **done)
        add(f"T2#{i+1} commit failed", phase="fail")
        add(f"API stops, T2#{i+1} commit done", phase="end", **done)
        add(f"API stops, T2#{i+1} commit failed", phase="end")
    if up and s.phase == "t2_done":
        add(f"intent#{i+1} ok", phase="end", intent=put(s.intent, i, "present"))
        add(f"intent#{i+1} failed", phase="end")
    if up and s.phase == "fail":
        cancelled = dict(attempt=put(s.attempt, i, "cancelled"), cc=put(s.cc, i, True))
        if M == "M5":
            add(f"cancel#{i+1} record first", phase="cancel_rec", cancel=put(s.cancel, i, "present"))
        elif M == "M4":
            add(f"cancel#{i+1} commit (unconditional)", phase="cancel_db", **cancelled)
        elif s.attempt[i] == "pending":
            add(f"conditional cancel#{i+1} commit", phase="cancel_db", **cancelled)
        else:
            add(f"conditional cancel#{i+1} 0 rows", phase="end")
    if up and s.phase == "cancel_db":
        add(f"cancel#{i+1} record write", phase="end", cancel=put(s.cancel, i, "present"))
    if up and s.phase == "cancel_rec":
        if s.attempt[i] == "pending":
            add(f"conditional cancel#{i+1} commit", phase="end",
                attempt=put(s.attempt, i, "cancelled"), cc=put(s.cc, i, True))
        else:
            add(f"conditional cancel#{i+1} 0 rows", phase="end")

    # ---- time ----
    for j in R:
        if s.t1[j] and not s.delta[j]:
            add(f"Δ#{j+1} passes", delta=put(s.delta, j, True))

    # ---- cleanup script ----
    for j in R:
        if serving(s) and s.delta[j] and s.attempt[j] == "pending" and not (s.phase == "committing" and j == i):
            add(f"cleanup: conditional cancel#{j+1}", attempt=put(s.attempt, j, "cancelled"), cc=put(s.cc, j, True))
        if serving(s) and s.attempt[j] == "cancelled" and s.cancel[j] == "none":
            add(f"cleanup: cancel#{j+1} record write", cancel=put(s.cancel, j, "present"))

    # ---- backup (snapshot check) ----
    dump_rejected = M != "M12" and any(s.attempt[j] == "pending" and s.delta[j] for j in R)
    if serving(s) and len(s.snaps) < MAX_BACKUPS and not dump_rejected:
        old = tuple(s.t1[j] and s.delta[j] for j in R)
        snap = Snap(s.a, s.b, s.seq_used, s.attempt,
                    tuple(x != "none" for x in s.intent), tuple(x != "none" for x in s.cancel), s.t2, old)
        add("backup", snaps=s.snaps + (snap,))

    # ---- failures ----
    if up and s.phase in IN_FLIGHT and s.phase != "committing":
        add("API process stops", phase="end")
    if up and s.snaps and s.restores < MAX_RESTORES:
        phase = "end" if s.phase in IN_FLIGHT else s.phase
        lost = dict(intent=("none",) * N, cancel=("none",) * N) if M == "M2" else {}
        add("server loss", server="lost", phase=phase, a=False, b=False,
            attempt=(None,) * N, seq_used=False, **lost)
    if M == "M3" and up:
        for j in R:
            if s.intent[j] == "present":
                add(f"compromise: intent#{j+1} deleted", intent=put(s.intent, j, "deleted"))
            if s.cancel[j] == "present":
                add(f"compromise: cancel#{j+1} deleted", cancel=put(s.cancel, j, "deleted"))

    # ---- restore ----
    if s.restores < MAX_RESTORES:
        phase = "end" if s.phase in IN_FLIGHT else s.phase
        for n, sn in enumerate(s.snaps):
            for age in ("young", "old"):
                if age == "young" and not young_possible(s, sn):
                    continue
                add(f"restore(S{n + 1},{age})", server="up", a=sn.a, b=sn.b, attempt=sn.attempt,
                    seq_used=sn.seq_used, rsnap=sn, age=age, rx="needed", phase=phase,
                    seen_intent=(False,) * N, seen_cancel=(False,) * N, read_done=False,
                    restores=s.restores + 1, rx_deleted_a=False, rx_deleted_b=False)

    # ---- record expiry: same retention, so earlier records expire first ----
    guarding = s.rx in RECOVERING and s.age == "young"
    for j in R:
        older_gone = all(s.intent[x] != "present" for x in range(j))       # the earlier attempt's intent record expires first
        if s.intent[j] == "present" and older_gone and not (guarding and intent_protected(s, s.rsnap, j)):
            add(f"intent#{j+1} expires", intent=put(s.intent, j, "expired"))
        if s.cancel[j] == "present" and s.intent[j] != "present" and not (guarding and cancel_protected(s, s.rsnap, j)):
            add(f"cancel#{j+1} expires", cancel=put(s.cancel, j, "expired"))

    # ---- re-purge ----
    if up and s.rx == "needed":
        if s.age == "old" and M != "M10":
            add("re-purge refused (old backup)", rx="aborted")
        else:
            if s.read_done:
                si, sc = s.seen_intent, s.seen_cancel
            else:
                si = tuple(x == "present" for x in s.intent)
                sc = tuple(x == "present" for x in s.cancel)
            rule = any(si[j] and not sc[j] and (s.attempt[j] != "cancelled" or M == "M9") for j in R)
            hit_a = s.a and rule
            hit_b = M == "M6" and s.b and rule
            add("re-purge 1: delete member", rx="user_done", a=s.a and not hit_a, b=s.b and not hit_b,
                seen_intent=si, seen_cancel=sc, read_done=True,
                rx_deleted_a=s.rx_deleted_a or hit_a, rx_deleted_b=s.rx_deleted_b or hit_b)
    if up and s.rx == "user_done":
        att = tuple(("done" if (s.seen_intent[j] and not s.seen_cancel[j]) else "cancelled")
                    if s.attempt[j] == "pending" else s.attempt[j] for j in R)
        add("re-purge 2: settle attempt", rx="cleanup", attempt=att)
    if up and s.rx == "cleanup":
        can = tuple("present" if (s.attempt[j] == "cancelled" and s.cancel[j] == "none") else s.cancel[j] for j in R)
        add("re-purge 3: add cancel record", rx="done", cancel=can)
    if up and s.rx in ("user_done", "cleanup"):
        add("re-purge interrupted (rerun)", rx="needed")
    return out


REPURGE = ["re-purge 1: delete member", "re-purge 2: settle attempt", "re-purge 3: add cancel record"]


def verdicts(s: State) -> dict:
    if s.rx != "done" or s.server != "up":
        return {}
    evidence = [(s.rsnap.attempt[j] == "cancelled") or s.seen_cancel[j] for j in R]
    # C: A deleted although every intent record seen at restore had cancel evidence
    c_bad = s.rx_deleted_a and all(evidence[j] for j in R if s.seen_intent[j])
    return {
        "I1": any(s.t2) and s.a,
        "I2": s.rx_deleted_b or (s.rx_deleted_a and not any(s.t1)),
        "C": c_bad,
        "E1": s.rx_deleted_a and any(s.t1) and not any(s.t2) and not c_bad,
    }


def bfs(start: State):
    parent = {start: None}
    order = []
    edges = 0
    q = deque([start])
    while q:
        s = q.popleft()
        order.append(s)
        for name, t in successors(s):
            edges += 1
            if t not in parent:
                parent[t] = (s, name)
                q.append(t)
    return parent, order, edges


def path_to(parent: dict, t: State) -> list:
    steps = []
    while parent[t] is not None:
        s, name = parent[t]
        steps.append(name)
        t = s
    return steps[::-1]


SYSTEM_FIELDS = ("a", "b", "attempt", "cancel", "rx")


def repurge_idempotent(s: State) -> bool:
    def go(st, names):
        for n in names:
            st = dict(successors(st))[n]
        return tuple(getattr(st, f) for f in SYSTEM_FIELDS)
    straight = go(s, REPURGE)
    return straight == go(s, REPURGE[:1] + ["re-purge interrupted (rerun)"] + REPURGE) == go(s, REPURGE[:2] + ["re-purge interrupted (rerun)"] + REPURGE)


if __name__ == "__main__":
    only = sys.argv[2:] or list(VARIANTS)       # e.g. python3 model_n.py 2 P
    print(f"{'target':<6} {'states':>8} {'edges':>9} {'I1':>5} {'I2':>5} {'C':>5} {'E1':>6} "
          f"{'refused':>8} {'not idem':>8}  (N={N})")
    for m in only:
        M = m
        parent, order, edges = bfs(State())
        judged = [s for s in order if verdicts(s)]
        c = {k: sum(1 for s in judged if verdicts(s)[k]) for k in ("I1", "I2", "C", "E1")}
        starts = [s for s in order if s.rx == "needed" and s.age == "young" and s.server == "up"]
        idem = sum(1 for s in starts if not repurge_idempotent(s))
        abort = sum(1 for s in order if s.rx == "aborted")
        print(f"{m:<6} {len(order):>8} {edges:>9} {c['I1']:>5} {c['I2']:>5} {c['C']:>5} "
              f"{c['E1']:>6} {abort:>8} {idem:>8}  {VARIANTS[m]}", flush=True)
        if N > 1:
            for key in ("I1", "I2", "C"):
                hit = next((s for s in judged if verdicts(s)[key]), None)
                if hit:
                    print(f"    {m} {key} shortest: {' -> '.join(path_to(parent, hit))}", flush=True)
        del parent, order, judged, starts
