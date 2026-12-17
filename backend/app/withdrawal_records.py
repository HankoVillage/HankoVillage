"""Withdrawal records (paper A, protocol P): what lets a restore from backup delete withdrawn accounts again.

Two kinds of object in the records bucket, both named after the attempt (withdrawal_attempts.attempt_id):

    withdrawals/<attempt_id>.json     intent record, written BEFORE the account is deleted (T2)
    withdrawals/<attempt_id>.cancel   cancel record, written only after the attempt row was
                                      conditionally changed pending -> cancelled (1 row)

Neither is ever rewritten: a retention rule on the bucket may forbid it, and a record that already
exists must keep its first content. The intent record holds no nickname or token, only what a
restore needs: the member id and sign-up time (both, so a member id reused after the restore never
matches a different account), the request time, the photo keys to delete and, from version 3, the
social provider and its member number so the server can unlink the Kakao account later.

The attempt row in the database holds no member data (it goes into every backup); this bucket is
the only place that links an attempt to a member.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from app.storage import Storage

PREFIX = "withdrawals/"
INTENT_SUFFIX = ".json"
CANCEL_SUFFIX = ".cancel"
FORMAT_VERSION = 3
READABLE_VERSIONS = (2, 3)  # 2: before the provider fields


@dataclass(frozen=True)
class IntentRecord:
    attempt_id: uuid.UUID
    user_id: int
    created_at: datetime
    requested_at: datetime
    photo_keys: tuple[str, ...]
    provider: str | None = None
    provider_id: str | None = None


@dataclass(frozen=True)
class Listing:
    """What the bucket held when it was listed: attempt ids with an intent / a cancel record."""

    intents: frozenset[uuid.UUID]
    cancels: frozenset[uuid.UUID]

    def to_json(self) -> str:
        return json.dumps(
            {"intents": sorted(map(str, self.intents)), "cancels": sorted(map(str, self.cancels))}
        )

    @classmethod
    def from_json(cls, text: str) -> "Listing":
        data = json.loads(text)
        return cls(
            intents=frozenset(uuid.UUID(v) for v in data["intents"]),
            cancels=frozenset(uuid.UUID(v) for v in data["cancels"]),
        )


def intent_key(attempt_id: uuid.UUID) -> str:
    return f"{PREFIX}{attempt_id}{INTENT_SUFFIX}"


def cancel_key(attempt_id: uuid.UUID) -> str:
    return f"{PREFIX}{attempt_id}{CANCEL_SUFFIX}"


def _utc_iso(value: datetime) -> str:
    # Refuse naive datetimes: their meaning depends on the session time zone, and a wrong offset
    # would make the restore miss the member (created_at must compare equal to the database value).
    if value.tzinfo is None:
        raise ValueError("timestamps in a withdrawal record must be timezone-aware")
    # Always six microsecond digits, the precision PostgreSQL stores for timestamptz.
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def encode_intent(record: IntentRecord) -> bytes:
    body = {
        "v": FORMAT_VERSION,
        "attempt_id": str(record.attempt_id),
        "user_id": record.user_id,
        "created_at": _utc_iso(record.created_at),
        "requested_at": _utc_iso(record.requested_at),
        "photo_keys": list(record.photo_keys),
        "provider": record.provider,
        "provider_id": record.provider_id,
    }
    return json.dumps(body, separators=(",", ":")).encode()


def decode_intent(data: bytes) -> IntentRecord:
    body = json.loads(data)
    if body.get("v") not in READABLE_VERSIONS:
        raise ValueError(f"unsupported withdrawal record version: {body.get('v')!r}")
    return IntentRecord(
        attempt_id=uuid.UUID(body["attempt_id"]),
        user_id=int(body["user_id"]),
        created_at=datetime.fromisoformat(body["created_at"]),
        requested_at=datetime.fromisoformat(body["requested_at"]),
        photo_keys=tuple(body["photo_keys"]),
        provider=body.get("provider"),
        provider_id=body.get("provider_id"),
    )


def write_intent(
    storage: Storage,
    attempt_id: uuid.UUID,
    user_id: int,
    created_at: datetime,
    requested_at: datetime,
    photo_keys: list[str | None],
    *,
    provider: str | None = None,
    provider_id: str | None = None,
) -> str:
    """Write the intent record once and return its key. Raises if the write fails.

    Called once per attempt. A failure (even a timeout, after which the object may exist)
    fails the whole attempt: the caller cancels the attempt and never retries this write.
    """
    record = IntentRecord(
        attempt_id=attempt_id,
        user_id=user_id,
        created_at=created_at,
        requested_at=requested_at,
        photo_keys=tuple(k for k in photo_keys if k),
        provider=provider,
        provider_id=provider_id,
    )
    key = intent_key(attempt_id)
    if not storage.put_new(key, encode_intent(record), "application/json"):
        raise FileExistsError(f"intent record already exists: {key}")
    return key


def read_intent(storage: Storage, attempt_id: uuid.UUID) -> IntentRecord | None:
    data = storage.get(intent_key(attempt_id))
    return None if data is None else decode_intent(data)


def write_cancel_if_absent(storage: Storage, attempt_id: uuid.UUID) -> bool:
    """Write the cancel record unless it is already there. Returns True if this call wrote it.

    Only call after the attempt row was conditionally cancelled (pending -> cancelled, 1 row):
    a cancel record for an attempt whose T2 committed would bring the account back after a restore.
    """
    # One request checks and writes, so the cleanup script and a background cancel writing at
    # the same time cannot collide (the server has no overwrite permission on this bucket).
    return storage.put_new(cancel_key(attempt_id), b"", "text/plain")


def list_records(storage: Storage) -> Listing:
    """List every intent and cancel record (all pages). Unknown object names are ignored."""
    intents: set[uuid.UUID] = set()
    cancels: set[uuid.UUID] = set()
    for key in storage.list_keys(PREFIX):
        name = key.removeprefix(PREFIX)
        for suffix, target in ((INTENT_SUFFIX, intents), (CANCEL_SUFFIX, cancels)):
            if name.endswith(suffix):
                try:
                    target.add(uuid.UUID(name.removesuffix(suffix)))
                except ValueError:
                    pass  # not a record name
    return Listing(intents=frozenset(intents), cancels=frozenset(cancels))
