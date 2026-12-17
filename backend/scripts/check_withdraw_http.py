"""Paper A, step 8: the withdrawal endpoint over real HTTP, in the TEST environment.

Run inside the api container of ~/hankovillage-sua (STORAGE_BACKEND=oci, hanko-test-* buckets):

  docker compose exec -T api python -m scripts.check_withdraw_http

Part 1 talks to the RUNNING test server (127.0.0.1:8000 inside the container), nothing replaced:
  H1  no access token                         -> 401, no attempt row
  H2  a token that is not a JWT               -> 403 REAUTH_FAILED, member kept, no attempt row
  H3  a JWT with an unknown key id (Kakao's real key list is fetched) -> 403 REAUTH_FAILED
  H4  an empty re-authentication token        -> 422
Part 2 starts a second server of the same app on 127.0.0.1:8099 in this process. Only the
Kakao check is replaced (the token is taken as the provider id), because a fresh Kakao ID token
needs a phone login. Everything else is real: routing, access token check, the database,
the OCI buckets and the background tasks that run after the answer is sent.
  H5  another account's id                    -> 403, member kept, no attempt row
  H6  normal                                  -> 204 with an empty body; after the answer the photos
                                                 leave OCI and photos_deleted_at is set
  H7  the same access token afterwards        -> 401 (the session went with the member)
  H8  a photo added after the record          -> 503 problem body without internal details;
                                                 after the answer the attempt is cancelled and the
                                                 cancel record is in OCI
Exit code 0 only if every check passed.
"""
import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

import uvicorn
from sqlalchemy import select

import app.routers.auth as auth
import app.withdrawal as withdrawal
from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.models.pattern import Pattern
from app.models.user import User
from app.models.withdrawal_attempt import WithdrawalAttempt
from app.models.yarn import Yarn
from app.photos import thumb_key
from app.sessions import start_session
from app.storage import get_private_storage, get_records_storage
from app.withdrawal_records import cancel_key, intent_key, read_intent

buckets = (settings.oci_records_bucket, settings.oci_private_bucket)
if settings.storage_backend != "oci" or not all(b.startswith("hanko-test-") for b in buckets):
    sys.exit(f"STOP: needs STORAGE_BACKEND=oci and hanko-test-* buckets, got {settings.storage_backend} {buckets}")

REAL = "http://127.0.0.1:8000"
STUB = "http://127.0.0.1:8099"
PATH = "/users/me/withdrawal"
records = get_records_storage()
photos = get_private_storage()
results: list[tuple[bool, str]] = []
cleanup_users: list[int] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS " if ok else "FAIL ") + label)


def post(base: str, access: str | None, token: str) -> tuple[int, str, bytes]:
    req = urllib.request.Request(base + PATH, data=json.dumps({"token": token}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    if access:
        req.add_header("Authorization", f"Bearer {access}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()


def code_of(body: bytes) -> str | None:
    try:
        return json.loads(body).get("code")
    except ValueError:
        return None


def make_member(tag: str, with_photos: bool) -> dict:
    pid = f"http-{uuid.uuid4().hex}"
    keys = [f"profile/{tag}-{uuid.uuid4().hex}.jpg", f"yarn/{tag}-{uuid.uuid4().hex}.jpg",
            f"pattern/{tag}-{uuid.uuid4().hex}.jpg"]
    with SessionLocal() as db:
        user = User(nickname=f"h{uuid.uuid4().hex[:8]}", provider="kakao", provider_id=pid,
                    profile_image_key=keys[0], terms_agreed_at=datetime.now(timezone.utc))
        db.add(user)
        db.flush()
        db.add(Yarn(user_id=user.id, name="yarn", label_image_key=keys[1]))
        db.add(Pattern(user_id=user.id, title="pattern", tag="etc", finished_photo_key=keys[2]))
        access, _refresh = start_session(db, user.id)
        db.commit()
        uid = user.id
    if with_photos:
        for k in keys:
            photos.put(k, b"x", "image/jpeg")
            photos.put(thumb_key(k), b"x", "image/jpeg")
    cleanup_users.append(uid)
    return {"id": uid, "pid": pid, "access": access, "keys": keys}


def attempt_ids() -> set:
    with SessionLocal() as db:
        return set(db.scalars(select(WithdrawalAttempt.attempt_id)).all())


def member_exists(uid: int) -> bool:
    with SessionLocal() as db:
        return db.get(User, uid) is not None


def wait_for(fn, seconds: float = 20.0):
    """Poll until fn() is truthy (background tasks run after the answer was sent)."""
    end = time.monotonic() + seconds
    while True:
        value = fn()
        if value or time.monotonic() > end:
            return value
        time.sleep(0.5)


# ---- Part 1: the running test server, nothing replaced.
m = make_member("real", with_photos=False)
ids = attempt_ids()

status, _, body = post(REAL, None, "x")
check(status == 401 and attempt_ids() == ids, f"H1 real server, no access token: {status} {code_of(body)}, no attempt row")

status, _, body = post(REAL, m["access"], "not-a-jwt")
check(status == 403 and code_of(body) == "REAUTH_FAILED" and member_exists(m["id"]) and attempt_ids() == ids,
      f"H2 real server, token is not a JWT: {status} {code_of(body)}, member kept={member_exists(m['id'])}")

b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
fake = f"{b64({'alg': 'RS256', 'kid': 'paper-a-unknown-key', 'typ': 'JWT'})}.{b64({'sub': m['pid']})}.c2ln"
status, _, body = post(REAL, m["access"], fake)
check(status == 403 and code_of(body) == "REAUTH_FAILED" and member_exists(m["id"]) and attempt_ids() == ids,
      f"H3 real server, JWT with an unknown key id: {status} {code_of(body)}, member kept={member_exists(m['id'])}")

status, _, body = post(REAL, m["access"], "")
check(status == 422 and member_exists(m["id"]) and attempt_ids() == ids,
      f"H4 real server, empty token: {status} {code_of(body)}")


# ---- Part 2: a second server of the same app; only the Kakao check is replaced.
auth.VERIFIERS["kakao"] = lambda token, max_age: token
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8099, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
if not wait_for(lambda: server.started, 15):
    sys.exit("STOP: the second server did not start")

m = make_member("other", with_photos=False)
ids = attempt_ids()
status, _, body = post(STUB, m["access"], f"http-{uuid.uuid4().hex}")
check(status == 403 and code_of(body) == "REAUTH_FAILED" and member_exists(m["id"]) and attempt_ids() == ids,
      f"H5 another account's id: {status} {code_of(body)}, member kept={member_exists(m['id'])}")

m = make_member("A", with_photos=True)
ids = attempt_ids()
status, ctype, body = post(STUB, m["access"], m["pid"])
new = attempt_ids() - ids
aid = next(iter(new)) if len(new) == 1 else None
def photos_done():
    with SessionLocal() as db:
        att = db.get(WithdrawalAttempt, aid) if aid else None
        return att is not None and att.photos_deleted_at is not None
done_after = wait_for(photos_done)
left = sum(photos.exists(k) + photos.exists(thumb_key(k)) for k in m["keys"])
rec = aid and read_intent(records, aid)
check(status == 204 and body == b"" and not member_exists(m["id"]) and done_after and left == 0
      and rec and set(rec.photo_keys) == set(m["keys"]),
      f"H6 normal: {status}, body {len(body)} bytes, member={member_exists(m['id'])}, "
      f"photos_deleted_at set after the answer={done_after}, photo files left in OCI={left}")

status, _, body = post(STUB, m["access"], m["pid"])
check(status == 401, f"H7 same access token after withdrawal: {status} {code_of(body)}")

m = make_member("C", with_photos=True)
real_write_intent = withdrawal.write_intent
def write_then_add_photo(*args, **kwargs):
    key = real_write_intent(*args, **kwargs)
    with SessionLocal() as other:
        other.add(Yarn(user_id=m["id"], name="late", label_image_key=f"yarn/late-{uuid.uuid4().hex}.jpg"))
        other.commit()
    return key
withdrawal.write_intent = write_then_add_photo
ids = attempt_ids()
try:
    status, ctype, body = post(STUB, m["access"], m["pid"])
finally:
    withdrawal.write_intent = real_write_intent
new = attempt_ids() - ids
aid = next(iter(new)) if len(new) == 1 else None
def cancelled():
    with SessionLocal() as db:
        att = db.get(WithdrawalAttempt, aid) if aid else None
        return att is not None and att.status == "cancelled" and records.exists(cancel_key(aid))
cancel_after = wait_for(cancelled)
problem = json.loads(body) if body else {}
leak = any(s in body.decode(errors="replace") for s in (str(aid), "Traceback", "Error", "photo_keys"))
left = sum(photos.exists(k) + photos.exists(thumb_key(k)) for k in m["keys"])
check(status == 503 and ctype.startswith("application/problem+json") and problem.get("code") == "WITHDRAWAL_UNAVAILABLE"
      and set(problem) == {"type", "title", "status", "detail", "code"} and not leak
      and member_exists(m["id"]) and cancel_after and records.exists(intent_key(aid)) and left == 6,
      f"H8 photo added: {status} {ctype.split(';')[0]} {problem.get('code')} detail={problem.get('detail')!r}, "
      f"internal details in body={leak}, member kept={member_exists(m['id'])}, "
      f"cancelled with cancel record in OCI after the answer={cancel_after}, photo files kept={left}")

server.should_exit = True

# Remove the test members still there and their photos (records stay: console, after the retention day).
with SessionLocal() as db:
    for uid in cleanup_users:
        user = db.get(User, uid)
        if user:
            db.delete(user)
    db.commit()
for k in m["keys"]:
    photos.delete(k)
    photos.delete(thumb_key(k))

failed = [label for ok, label in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
