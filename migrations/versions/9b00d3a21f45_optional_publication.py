"""Preserve unknown publication dates for company and indexed sources.

Revision ID: 9b00d3a21f45
Revises: 79ffee966bcd
"""

import sqlalchemy as sa
from alembic import op

revision = "9b00d3a21f45"
down_revision = "79ffee966bcd"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "vacancies", "published_at", existing_type=sa.DateTime(timezone=True), nullable=True
    )


def downgrade():
    # Do not fabricate publication dates just to permit an unsafe downgrade.
    op.alter_column(
        "vacancies", "published_at", existing_type=sa.DateTime(timezone=True), nullable=False
    )
