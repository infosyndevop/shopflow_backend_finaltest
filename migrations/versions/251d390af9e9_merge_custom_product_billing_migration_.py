"""merge custom product billing migration heads

Revision ID: 251d390af9e9
Revises: 4c5d6e7f8a9b, e1f2a3b4c5d6
Create Date: 2026-11-07 03:11:25.951301
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa



# revision identifiers, used by Alembic.
revision: str = '251d390af9e9'
down_revision: Union[str, Sequence[str], None] = ('4c5d6e7f8a9b', 'e1f2a3b4c5d6')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade database schema."""
    pass


def downgrade() -> None:
    """Downgrade database schema."""
    pass