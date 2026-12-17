"""create withdrawal_attempts (paper A)

Revision ID: b7d1e0a4c2f9
Revises: 9a6ef2536ffe
Create Date: 2026-12-17 22:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7d1e0a4c2f9'
down_revision: Union[str, Sequence[str], None] = '9a6ef2536ffe'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('withdrawal_attempts',
    sa.Column('attempt_id', sa.Uuid(), nullable=False),
    sa.Column('status', sa.String(length=10), server_default=sa.text("'pending'"), nullable=False),
    sa.Column('requested_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('photos_deleted_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('pending', 'done', 'cancelled')", name=op.f('ck_withdrawal_attempts_status_allowed')),
    sa.PrimaryKeyConstraint('attempt_id', name=op.f('pk_withdrawal_attempts'))
    )
    op.create_index('ix_withdrawal_attempts_status_requested_at', 'withdrawal_attempts', ['status', 'requested_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_withdrawal_attempts_status_requested_at', table_name='withdrawal_attempts')
    op.drop_table('withdrawal_attempts')
