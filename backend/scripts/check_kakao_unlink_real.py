"""Paper A, step 11b: ONE call to the REAL Kakao unlink API with a member number that cannot exist.

Run in the TEST environment after KAKAO_ADMIN_KEY was put in its .env (never in chat):

  docker compose exec -T api python -m scripts.check_kakao_unlink_real

It sends target_id=0, so no real member is unlinked. It shows how Kakao answers a member number
that is not linked to the app (HTTP status and Kakao error code), which the documentation does not
state. Nothing is written to the database. The key and the answer body are not printed.
"""
import sys
import time

from app.config import settings
from app.provider_unlink import unlink_provider

if not settings.kakao_admin_key:
    sys.exit("STOP: KAKAO_ADMIN_KEY is not set in this environment")
t = time.monotonic()
outcome, detail = unlink_provider("kakao", "0")
print(f"real Kakao unlink, member number 0: {outcome}, {detail}, {time.monotonic() - t:.3f} s")
