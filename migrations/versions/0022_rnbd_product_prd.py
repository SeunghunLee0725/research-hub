"""R&BD AI products: PRD text, its draft status and the source documents it is drafted from

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-10 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '0022'
down_revision: Union[str, Sequence[str], None] = '0021'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('products', sa.Column('prd', sa.Text(), nullable=True))
    op.add_column('products', sa.Column('prd_status', sa.String(10), nullable=True))
    op.add_column('products', sa.Column('prd_error', sa.Text(), nullable=True))
    op.add_column('products', sa.Column('prd_sources', postgresql.JSONB(), nullable=False,
                                        server_default=sa.text("'{}'")))
    op.create_check_constraint('product_prd_status_valid', 'products',
                               "prd_status IS NULL OR prd_status IN ('requested', 'drafted', 'failed')")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('product_prd_status_valid', 'products', type_='check')
    for column in ('prd_sources', 'prd_error', 'prd_status', 'prd'):
        op.drop_column('products', column)
