"""projects: output mode — write in the workdir directly, or work on a branch per task and open a draft PR

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-10 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0023'
down_revision: Union[str, Sequence[str], None] = '0022'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('projects', sa.Column('output_mode', sa.String(8), nullable=False, server_default='workdir'))
    op.create_check_constraint('project_output_mode_valid', 'projects', "output_mode IN ('workdir', 'pr')")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('project_output_mode_valid', 'projects', type_='check')
    op.drop_column('projects', 'output_mode')
