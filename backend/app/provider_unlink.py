"""Server-side unlink of the social account after a withdrawal (paper A).

The app unlinks Kakao only when it receives 204. When the answer is lost (the account is deleted
but the app shows an error) or a restore deletes the account again, nobody would unlink it, so the
server does it with the app's Admin key:

    POST {kakao_api_base}/v1/user/unlink
    Authorization: KakaoAK {kakao_admin_key}
    target_id_type=user_id&target_id={member number}

(Kakao Developers, Kakao Login REST API, "연결 끊기"). The member number is the `sub` of the
Kakao ID token, stored as users.provider_id.

Never log the Admin key or the member number.
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid

from sqlalchemy import func, update

from app.config import settings
from app.db import SessionLocal
from app.models.withdrawal_attempt import WithdrawalAttempt

logger = logging.getLogger(__name__)

UNLINKED = "unlinked"            # Kakao answered 200 with the same member number
NOT_NEEDED = "not_needed"        # not a Kakao account (Google: nothing to call on the server)
NOT_CONFIGURED = "not_configured"  # no Admin key: left for the cleanup script
NOT_LINKED = "not_linked"        # unlink failed, but the list of linked members shows it is not there
FAILED = "failed"                # any other answer or no answer: the cleanup script retries
# Every Kakao error stays FAILED, also -101 ("not linked to the app"): the documentation does not say
# that unlink answers -101 for an already unlinked member, and a failure must never be recorded as
# done (decision 2026-12-18). Instead, after a failed unlink the server ASKS Kakao: the list of
# members linked to the app (GET /v1/user/ids, Admin key; "앱에 연결된 사용자들의 회원번호 목록").
# Only when the member number is verifiably not in that list is the link counted as gone.
# Not stated in the documentation: whether dormant or preregistered members are in the list.
# Rows still failing after the report limit go to a person.
# Measured 2026-12-18 with the real API: target_id=0 -> HTTP 400, code -2 (invalid parameter).


def unlink_provider(provider: str | None, provider_id: str | None) -> tuple[str, str]:
    """Call Kakao's unlink. Returns (outcome, detail); detail has the HTTP status and Kakao code only."""
    if provider != "kakao" or not provider_id:
        return NOT_NEEDED, ""
    if not settings.kakao_admin_key:
        return NOT_CONFIGURED, ""
    body = urllib.parse.urlencode({"target_id_type": "user_id", "target_id": provider_id}).encode()
    request = urllib.request.Request(
        settings.kakao_api_base.rstrip("/") + "/v1/user/unlink",
        data=body,
        method="POST",
        headers={
            "Authorization": f"KakaoAK {settings.kakao_admin_key}",
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=settings.kakao_unlink_timeout_seconds) as response:
            answer = json.loads(response.read() or b"{}")
            if response.status == 200 and str(answer.get("id")) == provider_id:
                return UNLINKED, "http 200"
            return FAILED, f"http {response.status} unexpected body"
    except urllib.error.HTTPError as exc:
        try:
            code = json.loads(exc.read() or b"{}").get("code")
        except ValueError:
            code = None
        return FAILED, f"http {exc.code} code {code}"
    except Exception as exc:  # noqa: BLE001 - timeouts, DNS, connection: all retried later
        return FAILED, type(exc).__name__


def link_status(provider_id: str) -> str:
    """"linked", "not_linked" or "unknown", from ONE request to the list of linked members.

    from_id=<number>&limit=1&order=asc returns the smallest linked member number >= the given one:
    the number itself if it is linked, a larger one or nothing if it is not.
    """
    query = urllib.parse.urlencode({"from_id": provider_id, "limit": 1, "order": "asc"})
    request = urllib.request.Request(
        settings.kakao_api_base.rstrip("/") + "/v1/user/ids?" + query,
        method="GET",
        headers={
            "Authorization": f"KakaoAK {settings.kakao_admin_key}",
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=settings.kakao_unlink_timeout_seconds) as response:
            answer = json.loads(response.read() or b"{}")
    except Exception as exc:  # noqa: BLE001 - any failure: we do not know
        logger.warning("Kakao linked-member list failed: %s", getattr(exc, "code", type(exc).__name__))
        return "unknown"
    elements = answer.get("elements")
    if not isinstance(elements, list):
        return "unknown"
    if elements and str(elements[0]) == provider_id:
        return "linked"
    return "not_linked"


def unlink_after_withdrawal(attempt_id: uuid.UUID, provider: str | None, provider_id: str | None) -> str:
    """Unlink, then set provider_unlinked_at when the link is gone or nothing was needed."""
    outcome, detail = unlink_provider(provider, provider_id)
    if outcome == FAILED and provider == "kakao" and provider_id:
        status = link_status(provider_id)
        logger.info("Provider unlink failed (%s); linked-member list says %s: attempt=%s", detail, status, attempt_id)
        if status == "not_linked":
            outcome = NOT_LINKED
    if outcome in (UNLINKED, NOT_NEEDED, NOT_LINKED):
        try:
            with SessionLocal() as db:
                db.execute(
                    update(WithdrawalAttempt)
                    .where(WithdrawalAttempt.attempt_id == attempt_id)
                    .values(provider_unlinked_at=func.now(), updated_at=func.now())
                )
                db.commit()
        except Exception:
            logger.error("Could not mark the provider unlinked: attempt=%s", attempt_id, exc_info=True)
            return FAILED
    elif outcome == FAILED:
        logger.warning("Provider unlink failed (%s): attempt=%s", detail, attempt_id)
    return outcome
