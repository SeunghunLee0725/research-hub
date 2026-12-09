"""R&BD AI workspace: products and their track projects, gates G1-G5, requirements, work BOM,
ERP snapshots, and approvals that must come before gate passes, mail and external sharing

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-09 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '0017'
down_revision: Union[str, Sequence[str], None] = '0016'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _now():
    return sa.func.now()


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'products',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('slug', sa.String(64), nullable=False, unique=True),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('status', sa.String(8), server_default='active', nullable=False),
        sa.Column('erp_project_id', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'paused', 'closed')", name='product_status_valid'),
    )
    op.create_table(
        'product_tracks',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id', ondelete='CASCADE'), nullable=False),
        sa.Column('track', sa.String(8), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id', ondelete='CASCADE'),
                  nullable=False, unique=True),
        sa.CheckConstraint("track IN ('design', 'fw', 'sw', 'test')", name='product_track_valid'),
        sa.UniqueConstraint('product_id', 'track', name='one_project_per_track'),
    )
    op.create_table(
        'action_approvals',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('action', sa.String(16), nullable=False),
        sa.Column('dedup_key', sa.String(200), nullable=False),
        sa.Column('payload', postgresql.JSONB(), nullable=False),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('status', sa.String(8), server_default='pending', nullable=False),
        sa.Column('requested_at', sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decided_by', sa.String(64), nullable=True),
        sa.Column('executed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('telegram_message_id', sa.BigInteger(), nullable=True),
        sa.CheckConstraint("action IN ('gate_pass', 'mail_send', 'external_share')",
                           name='action_approval_action_valid'),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected', 'expired', 'executed')",
                           name='action_approval_status_valid'),
        sa.CheckConstraint("status <> 'executed' OR (decided_at IS NOT NULL AND executed_at IS NOT NULL)",
                           name='action_approval_executed_after_decision'),
        sa.CheckConstraint("status NOT IN ('approved', 'rejected') OR (decided_at IS NOT NULL AND decided_by IS NOT NULL)",
                           name='action_approval_decision_recorded'),
    )
    op.create_index('one_pending_action_approval', 'action_approvals', ['dedup_key'], unique=True,
                    postgresql_where=sa.text("status = 'pending'"))
    op.create_table(
        'gates',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id', ondelete='CASCADE'), nullable=False),
        sa.Column('code', sa.String(2), nullable=False),
        sa.Column('status', sa.String(8), server_default='open', nullable=False),
        sa.Column('criteria', sa.Text(), nullable=True),
        sa.Column('passed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('approval_id', sa.Integer(), sa.ForeignKey('action_approvals.id', ondelete='RESTRICT'),
                  nullable=True, unique=True),
        sa.CheckConstraint("code IN ('G1', 'G2', 'G3', 'G4', 'G5')", name='gate_code_valid'),
        sa.CheckConstraint("status IN ('open', 'passed')", name='gate_status_valid'),
        sa.CheckConstraint("status <> 'passed' OR passed_at IS NOT NULL", name='gate_passed_has_time'),
        sa.CheckConstraint("status <> 'passed' OR approval_id IS NOT NULL", name='gate_passed_has_approval'),
        sa.UniqueConstraint('product_id', 'code', name='one_gate_per_code'),
    )
    op.create_table(
        'requirements',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id', ondelete='CASCADE'), nullable=False),
        sa.Column('code', sa.String(16), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('detail', sa.Text(), nullable=True),
        sa.Column('acceptance', sa.Text(), nullable=True),
        sa.Column('priority', sa.String(8), server_default='must', nullable=False),
        sa.Column('status', sa.String(8), server_default='draft', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.CheckConstraint("priority IN ('must', 'should', 'could')", name='requirement_priority_valid'),
        sa.CheckConstraint("status IN ('draft', 'agreed', 'dropped')", name='requirement_status_valid'),
        sa.UniqueConstraint('product_id', 'code', name='one_requirement_per_code'),
    )
    op.create_table(
        'work_bom_lines',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id', ondelete='CASCADE'), nullable=False),
        sa.Column('line_no', sa.Integer(), nullable=False),
        sa.Column('part_name', sa.String(200), nullable=False),
        sa.Column('spec', sa.Text(), nullable=True),
        sa.Column('qty', sa.Numeric(14, 3), nullable=False),
        sa.Column('unit', sa.String(16), nullable=False),
        sa.Column('erp_item_code', sa.String(64), nullable=True),
        sa.Column('supplier_hint', sa.String(200), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.CheckConstraint('qty > 0', name='bom_qty_positive'),
        sa.UniqueConstraint('product_id', 'line_no', name='one_bom_line_per_no'),
    )
    op.create_table(
        'erp_snapshots',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id', ondelete='SET NULL'), nullable=True),
        sa.Column('endpoint', sa.String(200), nullable=False),
        sa.Column('params', postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column('response', postgresql.JSONB(), nullable=False),
        sa.Column('response_sha256', sa.String(64), nullable=False),
        sa.Column('purpose', sa.String(200), nullable=False),
        sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=_now(), nullable=False),
    )
    op.create_index('erp_snapshots_product_at', 'erp_snapshots', ['product_id', 'fetched_at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('erp_snapshots_product_at', 'erp_snapshots')
    op.drop_table('erp_snapshots')
    op.drop_table('work_bom_lines')
    op.drop_table('requirements')
    op.drop_table('gates')
    op.drop_index('one_pending_action_approval', 'action_approvals')
    op.drop_table('action_approvals')
    op.drop_table('product_tracks')
    op.drop_table('products')
