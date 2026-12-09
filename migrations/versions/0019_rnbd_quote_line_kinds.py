"""R&BD AI quotes: lines are items, discounts or fees (only discounts may be negative),
and a mail that turns out to hold no quote is no_quote rather than failed

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-10 09:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0019'
down_revision: Union[str, Sequence[str], None] = '0018'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD = "('received', 'extracted', 'failed', 'reviewed', 'duplicate')"
_NEW = "('received', 'extracted', 'failed', 'reviewed', 'duplicate', 'no_quote')"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('quote_lines', sa.Column('kind', sa.String(10), server_default='item', nullable=False))
    op.create_check_constraint('quote_line_kind_valid', 'quote_lines', "kind IN ('item', 'discount', 'fee')")
    for name, column in (('quote_line_price_valid', 'unit_price'), ('quote_line_amount_valid', 'amount')):
        op.drop_constraint(name, 'quote_lines', type_='check')
        op.create_check_constraint(name, 'quote_lines', f"{column} IS NULL OR {column} >= 0 OR kind = 'discount'")
    op.drop_constraint('quote_status_valid', 'quotes', type_='check')
    op.create_check_constraint('quote_status_valid', 'quotes', f"status IN {_NEW}")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("UPDATE quotes SET status = 'failed', error = 'no_quote (0019 되돌림)' WHERE status = 'no_quote'")
    op.drop_constraint('quote_status_valid', 'quotes', type_='check')
    op.create_check_constraint('quote_status_valid', 'quotes', f"status IN {_OLD}")
    op.execute("DELETE FROM quote_lines WHERE kind = 'discount' AND (unit_price < 0 OR amount < 0)")
    for name, column in (('quote_line_price_valid', 'unit_price'), ('quote_line_amount_valid', 'amount')):
        op.drop_constraint(name, 'quote_lines', type_='check')
        op.create_check_constraint(name, 'quote_lines', f"{column} IS NULL OR {column} >= 0")
    op.drop_constraint('quote_line_kind_valid', 'quote_lines', type_='check')
    op.drop_column('quote_lines', 'kind')
