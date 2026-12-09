"""R&BD AI quotes: a person's check of each extracted line against the original (ok or wrong, with a note)

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-10 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0020'
down_revision: Union[str, Sequence[str], None] = '0019'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('quote_lines', sa.Column('review', sa.String(5), nullable=True))
    op.add_column('quote_lines', sa.Column('review_note', sa.Text(), nullable=True))
    op.add_column('quote_lines', sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint('quote_line_review_valid', 'quote_lines', "review IS NULL OR review IN ('ok', 'wrong')")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('quote_line_review_valid', 'quote_lines', type_='check')
    op.drop_column('quote_lines', 'reviewed_at')
    op.drop_column('quote_lines', 'review_note')
    op.drop_column('quote_lines', 'review')
