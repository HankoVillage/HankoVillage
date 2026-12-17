"""Paper A, step 11: the server unlinks the Kakao account after a withdrawal. FAKE Kakao server.

Throwaway database only (it creates and deletes members). A fake Kakao API runs in this process on
127.0.0.1; records and photos go to temporary local folders.

  python -u -m scripts.check_provider_unlink

  U1  normal withdrawal: one POST /v1/user/unlink with the Admin key and the member number;
      provider_unlinked_at set; the intent record carries provider and member number
  U2  committed but the answer was lost (503): no unlink at the time; the cleanup script unlinks
      from the intent record (and deletes the photos)
  U3  Kakao answers 500: left empty; the cleanup retries while it fails, then succeeds
  U4  Kakao never answers: the call gives up after the timeout (3 s)
  U5  a Google member: nothing to call, provider_unlinked_at set
  U6  no Admin key: nothing sent, left for later
  U7  an intent record of version 2 (no provider fields) is still read
  V1  unlink fails (-101) and the number is not in the linked-member list: counted as not linked
  V2  unlink fails (-101) but the number is still listed: stays failed
  V3  unlink fails and the list fails: stays failed
  V4  the list starts with a larger number, or is empty: not linked
Exit code 0 only if every check passed.
"""
import asyncio
import json
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sqlalchemy import select

import app.routers.auth as auth
import scripts.withdrawal_cleanup as cleanup
from app.config import settings
from app.db import SessionLocal
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.provider_unlink import FAILED, NOT_CONFIGURED, unlink_provider
from app.storage import LocalStorage
from app.withdrawal_records import decode_intent, intent_key, read_intent

records = LocalStorage(tempfile.mkdtemp(prefix="records-"))
photos = LocalStorage(tempfile.mkdtemp(prefix="photos-"))
auth.get_records_storage = lambda: records
auth.get_private_storage = lambda: photos
for name in ("kakao", "google"):
    auth.VERIFIERS[name] = lambda token, max_age: token  # stub: the token is the provider id
results: list[tuple[bool, str]] = []


# ---- Fake Kakao API.
class Fake:
    mode = "ok"          # unlink: ok | error | minus101 | silent
    list_mode = "ok"     # linked-member list: ok | error (follows mode "error" too)
    linked: set[int] = set()
    requests: list[dict] = []


def posts() -> list[dict]:
    return [r for r in Fake.requests if r["method"] == "POST"]


def gets() -> list[dict]:
    return [r for r in Fake.requests if r["method"] == "GET"]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        params = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
        Fake.requests.append({"method": "POST", "path": self.path, "auth": self.headers.get("Authorization"),
                              "type": self.headers.get("Content-Type"), "params": params})
        if Fake.mode == "silent":
            time.sleep(6)
            return
        if Fake.mode == "error":
            self._answer(500, {"msg": "internal error", "code": -1})
            return
        if Fake.mode == "minus101":
            self._answer(400, {"msg": "NotRegisteredUserException", "code": -101})
            return
        Fake.linked.discard(int(params["target_id"]))
        self._answer(200, {"id": int(params["target_id"])})

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        params = dict(urllib.parse.parse_qsl(url.query))
        Fake.requests.append({"method": "GET", "path": url.path, "auth": self.headers.get("Authorization"),
                              "params": params})
        if Fake.list_mode == "error" or Fake.mode == "error":
            self._answer(500, {"msg": "internal error", "code": -1})
            return
        start, limit = int(params.get("from_id", 0)), int(params.get("limit", 100))
        elements = sorted(i for i in Fake.linked if i >= start)[:limit]
        self._answer(200, {"elements": elements, "after_url": None})

    def _answer(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
settings.kakao_api_base = f"http://127.0.0.1:{server.server_address[1]}"
settings.kakao_admin_key = "fake-admin-key-for-the-test"


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def make_member(provider: str = "kakao") -> tuple[int, str, list[str]]:
    pid = str(uuid.uuid4().int % 10**10)  # looks like a Kakao member number
    Fake.linked.add(int(pid))
    keys = [f"profile/u-{uuid.uuid4().hex}.jpg", f"yarn/u-{uuid.uuid4().hex}.jpg"]
    with SessionLocal() as db:
        user = User(nickname=f"u{uuid.uuid4().hex[:8]}", provider=provider, provider_id=pid,
                    profile_image_key=keys[0], terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="yarn", label_image_key=keys[1]))
        db.commit()
        uid = user.id
    for k in keys:
        photos.put(k, b"x", "image/jpeg")
        photos.put(thumb_key(k), b"x", "image/jpeg")
    return uid, pid, keys


def attempt_ids() -> set:
    with SessionLocal() as db:
        return set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())


def withdraw(uid: int, pid: str):
    before = attempt_ids()
    with SessionLocal() as db:
        response = auth.withdraw(auth.WithdrawalRequest(token=pid), user=db.get(User, uid), db=db)
    if response.background is not None:
        asyncio.run(response.background())
    new = attempt_ids() - before
    return response, (new.pop() if len(new) == 1 else None)


def row(aid):
    with SessionLocal() as db:
        return db.get(WithdrawalAttempt, aid)


def run_cleanup() -> cleanup.Report:
    return cleanup.run(records, photos, settings.withdrawal_delta_seconds,
                       settings.withdrawal_photo_report_seconds, settings.withdrawal_record_retention_seconds)


# U1: normal.
Fake.mode, Fake.requests = "ok", []
uid, pid, keys = make_member()
response, aid = withdraw(uid, pid)
rec = read_intent(records, aid)
r = row(aid)
sent = posts()
check(response.status_code == 204 and len(Fake.requests) == 1 and sent[0]["path"] == "/v1/user/unlink"
      and sent[0]["auth"] == "KakaoAK fake-admin-key-for-the-test"
      and sent[0]["type"].startswith("application/x-www-form-urlencoded")
      and sent[0]["params"] == {"target_id_type": "user_id", "target_id": pid}
      and r.provider_unlinked_at is not None and r.photos_deleted_at is not None
      and rec.provider == "kakao" and rec.provider_id == pid,
      f"U1 normal: {response.status_code}, requests={len(sent)} {sent[0]['path'] if sent else ''}, "
      f"params match={bool(sent) and sent[0]['params'] == {'target_id_type': 'user_id', 'target_id': pid}}, "
      f"unlinked_at set={r.provider_unlinked_at is not None}, record has provider and number={rec.provider == 'kakao' and rec.provider_id == pid}")

# U2: committed, answer lost.
original = auth.withdraw_account
def commit_then_raise(db, user_id, recs):
    real_commit, calls = db.commit, {"n": 0}
    def commit():
        calls["n"] += 1
        real_commit()
        if calls["n"] == 2:
            raise RuntimeError("injected: committed, but the answer was lost")
    db.commit = commit
    return original(db, user_id, recs)
auth.withdraw_account = commit_then_raise
Fake.requests = []
uid, pid, keys = make_member()
try:
    response, aid = withdraw(uid, pid)
finally:
    auth.withdraw_account = original
at_answer = len(Fake.requests)
r_before = row(aid)
report = run_cleanup()
r = row(aid)
check(response.status_code == 503 and r_before.status == "done" and at_answer == 0
      and r_before.provider_unlinked_at is None and aid in report.unlinked
      and len(posts()) == 1 and posts()[0]["params"]["target_id"] == pid
      and r.provider_unlinked_at is not None and r.photos_deleted_at is not None,
      f"U2 answer lost: {response.status_code}, {r_before.status}, unlink requests at the answer={at_answer}; "
      f"cleanup unlinked={aid in report.unlinked}, photos deleted={r.photos_deleted_at is not None}")

# U3: Kakao answers 500, then recovers.
Fake.mode, Fake.requests = "error", []
uid, pid, keys = make_member()
response, aid = withdraw(uid, pid)
first = row(aid).provider_unlinked_at
report_fail = run_cleanup()
Fake.mode = "ok"
report_ok = run_cleanup()
check(response.status_code == 204 and first is None and aid in report_fail.unlink_failed
      and aid in report_ok.unlinked and row(aid).provider_unlinked_at is not None and len(posts()) == 3,
      f"U3 Kakao 500: 204, left empty={first is None}, cleanup while failing -> failed={aid in report_fail.unlink_failed}, "
      f"after recovery -> unlinked={aid in report_ok.unlinked}, unlink requests={len(posts())}")

# U4: Kakao never answers.
Fake.mode = "silent"
t = time.monotonic()
outcome, detail = unlink_provider("kakao", "123")
elapsed = time.monotonic() - t
Fake.mode = "ok"
check(outcome == FAILED and settings.kakao_unlink_timeout_seconds <= elapsed < settings.kakao_unlink_timeout_seconds + 1.5,
      f"U4 Kakao silent: {outcome} ({detail}) after {elapsed:.3f} s (timeout {settings.kakao_unlink_timeout_seconds} s)")

# U5: Google member.
Fake.requests = []
uid, pid, keys = make_member("google")
response, aid = withdraw(uid, pid)
check(response.status_code == 204 and not Fake.requests and row(aid).provider_unlinked_at is not None,
      f"U5 Google member: {response.status_code}, requests={len(Fake.requests)}, marked={row(aid).provider_unlinked_at is not None}")

# U6: no Admin key.
settings.kakao_admin_key = ""
Fake.requests = []
uid, pid, keys = make_member()
response, aid = withdraw(uid, pid)
outcome, _ = unlink_provider("kakao", pid)
check(response.status_code == 204 and outcome == NOT_CONFIGURED and not Fake.requests
      and row(aid).provider_unlinked_at is None,
      f"U6 no Admin key: {outcome}, requests={len(Fake.requests)}, left empty={row(aid).provider_unlinked_at is None}")
settings.kakao_admin_key = "fake-admin-key-for-the-test"
report = run_cleanup()  # now configured: the cleanup unlinks it
check(aid in report.unlinked and row(aid).provider_unlinked_at is not None,
      f"U6 key added later: cleanup unlinked={aid in report.unlinked}")

# U7: version 2 record.
old = json.dumps({"v": 2, "attempt_id": str(uuid.uuid4()), "user_id": 1,
                  "created_at": "2026-12-17T00:00:00.000000+00:00",
                  "requested_at": "2026-12-17T00:00:00.000000+00:00", "photo_keys": []}).encode()
rec2 = decode_intent(old)
check(rec2.provider is None and rec2.provider_id is None and unlink_provider(rec2.provider, rec2.provider_id)[0] == "not_needed",
      "U7 version 2 record read, no provider: nothing to unlink")

# V1-V4: after a failed unlink the server asks Kakao's list of linked members.
from app.provider_unlink import NOT_LINKED, link_status, unlink_after_withdrawal  # noqa: E402

def attempt_row_for_test() -> uuid.UUID:
    with SessionLocal() as db:
        att = WithdrawalAttempt(attempt_id=uuid.uuid4(), status="done")
        db.add(att)
        db.commit()
        return att.attempt_id

# V1: Kakao answers -101 and the member is NOT in the linked list (the app unlinked it already).
Fake.mode, Fake.list_mode, Fake.requests = "minus101", "ok", []
pid = "4000000001"
Fake.linked.discard(int(pid))
aid = attempt_row_for_test()
outcome = unlink_after_withdrawal(aid, "kakao", pid)
g = gets()
check(outcome == NOT_LINKED and row(aid).provider_unlinked_at is not None and len(g) == 1
      and g[0]["path"] == "/v1/user/ids" and g[0]["auth"] == "KakaoAK fake-admin-key-for-the-test"
      and g[0]["params"] == {"from_id": pid, "limit": "1", "order": "asc"},
      f"V1 unlink -101, not in the linked list: {outcome}, marked={row(aid).provider_unlinked_at is not None}, "
      f"list request {g[0]['path'] if g else None} {g[0]['params'] if g else None}")

# V2: Kakao answers -101 but the member IS still in the linked list: stays failed.
Fake.requests = []
pid = "4000000002"
Fake.linked.add(int(pid))
aid = attempt_row_for_test()
outcome = unlink_after_withdrawal(aid, "kakao", pid)
check(outcome == FAILED and row(aid).provider_unlinked_at is None and len(gets()) == 1,
      f"V2 unlink -101, still in the linked list: {outcome}, left empty={row(aid).provider_unlinked_at is None}")

# V3: unlink fails and the list fails too: unknown, stays failed.
Fake.mode, Fake.list_mode, Fake.requests = "minus101", "error", []
aid = attempt_row_for_test()
outcome = unlink_after_withdrawal(aid, "kakao", "4000000003")
check(outcome == FAILED and row(aid).provider_unlinked_at is None,
      f"V3 unlink fails, list fails: {outcome}, left empty={row(aid).provider_unlinked_at is None}")

# V4: the next linked number is larger, or the list is empty: not linked.
Fake.list_mode = "ok"
Fake.linked = {4000000010}
larger = link_status("4000000005")
Fake.linked = set()
empty = link_status("4000000005")
check(larger == "not_linked" and empty == "not_linked",
      f"V4 next linked number is larger: {larger}; empty list: {empty}")
Fake.mode = "ok"

server.shutdown()
failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
