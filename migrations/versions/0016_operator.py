"""hub operator: a Claude model on the hub reviews tasks that stay stuck and decides how to get them going

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-03 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '0016'
down_revision: Union[str, Sequence[str], None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'operator_decisions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('task_id', sa.Integer(), sa.ForeignKey('tasks.id', ondelete='CASCADE'), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('model', sa.String(64), nullable=False),
        sa.Column('action', sa.String(16), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('diagnosis', sa.Text(), nullable=False),
        sa.Column('human_message', sa.Text(), nullable=True),
        sa.Column('not_before', sa.DateTime(timezone=True), nullable=True),
        sa.Column('payload', postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False),
        sa.CheckConstraint("status IN ('applied', 'waiting', 'escalated', 'failed')", name='operator_status_valid'),
    )
    op.create_index('operator_decisions_task_at', 'operator_decisions', ['task_id', 'at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('operator_decisions_task_at', 'operator_decisions')
    op.drop_table('operator_decisions')
