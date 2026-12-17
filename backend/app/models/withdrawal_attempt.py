import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class WithdrawalAttempt(Base):
    """One withdrawal attempt (paper A, protocol P).

    Holds NO member data: this table goes into every daily backup, and a withdrawn member must
    not leave a trace there. The member id, sign-up time and photo keys live only in the
    intent record (records bucket), named after attempt_id.

    status moves once: pending -> done (T2 committed) or pending -> cancelled (failure/cleanup).
    """

    __tablename__ = "withdrawal_attempts"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'done', 'cancelled')", name="status_allowed"),
        # Cleanup and the backup snapshot check look for old pending rows.
        Index("ix_withdrawal_attempts_status_requested_at", "status", "requested_at"),
    )

    attempt_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(String(10), server_default=text("'pending'"))
    # Set by the DATABASE clock (now()), never by the app: the backup snapshot check compares it
    # with the database's clock_timestamp(), so both sides must use the same clock.
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    photos_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the social account link is gone (Kakao unlink done by the server) or needs nothing
    # (other providers). Empty on a done row: the cleanup script retries from the intent record.
    provider_unlinked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
