"""withdrawal_attempts.provider_unlinked_at (paper A, server-side Kakao unlink)

Revision ID: c4e8f1a2b3d5
Revises: b7d1e0a4c2f9
Create Date: 2026-12-18 02:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4e8f1a2b3d5'
down_revision: Union[str, Sequence[str], None] = 'b7d1e0a4c2f9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('withdrawal_attempts', sa.Column('provider_unlinked_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('withdrawal_attempts', 'provider_unlinked_at')
