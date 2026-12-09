"""R&BD AI quote workspace: one quote per labelled mail, its original attachments, and extracted lines
that keep a pointer to where each figure sits in the original

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-09 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '0018'
down_revision: Union[str, Sequence[str], None] = '0017'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'quotes',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('gmail_message_id', sa.String(64), nullable=False, unique=True),
        sa.Column('gmail_thread_id', sa.String(64), nullable=True),
        sa.Column('from_addr', sa.String(320), nullable=False),
        sa.Column('subject', sa.Text(), nullable=False),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('body_text', sa.Text(), nullable=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id', ondelete='SET NULL'), nullable=True),
        sa.Column('supplier_name', sa.String(200), nullable=True),
        sa.Column('status', sa.String(10), server_default='received', nullable=False),
        sa.Column('extraction', postgresql.JSONB(), nullable=True),
        sa.Column('extracted_by', sa.String(64), nullable=True),
        sa.Column('extracted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('extract_attempts', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('received', 'extracted', 'failed', 'reviewed', 'duplicate')", name='quote_status_valid'),
    )
    op.create_table(
        'quote_attachments',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('quote_id', sa.Integer(), sa.ForeignKey('quotes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('filename', sa.String(255), nullable=False),
        sa.Column('mime_type', sa.String(128), nullable=False),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('size_bytes', sa.BigInteger(), nullable=False),
        sa.Column('stored_path', sa.Text(), nullable=False),
        sa.CheckConstraint('size_bytes >= 0', name='quote_attachment_size_valid'),
        sa.UniqueConstraint('quote_id', 'sha256', name='one_attachment_per_content'),
    )
    op.create_table(
        'quote_lines',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('quote_id', sa.Integer(), sa.ForeignKey('quotes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('line_no', sa.Integer(), nullable=False),
        sa.Column('item_name', sa.String(300), nullable=False),
        sa.Column('spec', sa.Text(), nullable=True),
        sa.Column('qty', sa.Numeric(14, 3), nullable=True),
        sa.Column('unit', sa.String(16), nullable=True),
        sa.Column('unit_price', sa.Numeric(16, 2), nullable=True),
        sa.Column('amount', sa.Numeric(18, 2), nullable=True),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('vat_included', sa.Boolean(), nullable=True),
        sa.Column('moq', sa.Numeric(14, 3), nullable=True),
        sa.Column('lead_time_days', sa.Integer(), nullable=True),
        sa.Column('source_ref', sa.Text(), nullable=False),
        sa.Column('bom_line_id', sa.Integer(), sa.ForeignKey('work_bom_lines.id', ondelete='SET NULL'),
                  nullable=True),
        sa.CheckConstraint('unit_price IS NULL OR unit_price >= 0', name='quote_line_price_valid'),
        sa.CheckConstraint('amount IS NULL OR amount >= 0', name='quote_line_amount_valid'),
        sa.CheckConstraint('qty IS NULL OR qty > 0', name='quote_line_qty_valid'),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name='quote_line_currency_valid'),
        sa.CheckConstraint('length(source_ref) > 0', name='quote_line_has_source'),
        sa.UniqueConstraint('quote_id', 'line_no', name='one_quote_line_per_no'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('quote_lines')
    op.drop_table('quote_attachments')
    op.drop_table('quotes')
