"""Backfill exact category and no-work-experience metadata for owner filters.

Revision ID: d6f3a14b902c
Revises: c4e2a9f1b7d3
"""

import sqlalchemy as sa
from alembic import op

revision = "d6f3a14b902c"
down_revision = "c4e2a9f1b7d3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "vacancies", sa.Column("category", sa.String(24), server_default="backend", nullable=False)
    )
    op.add_column(
        "vacancies",
        sa.Column("no_work_experience", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    from jobradar.experience import accepts_no_work_experience
    from jobradar.preferences import vacancy_category

    connection = op.get_bind()
    previous_id = 0
    while True:
        rows = (
            connection.execute(
                sa.text(
                    "SELECT id,title,experience_requirement,description FROM vacancies "
                    "WHERE id > :previous ORDER BY id LIMIT 250"
                ),
                {"previous": previous_id},
            )
            .mappings()
            .all()
        )
        if not rows:
            break
        connection.execute(
            sa.text(
                "UPDATE vacancies SET category=:category, no_work_experience=:entry WHERE id=:id"
            ),
            [
                {
                    "id": row["id"],
                    "category": vacancy_category(row["title"]),
                    "entry": accepts_no_work_experience(
                        row["title"], row["experience_requirement"], row["description"]
                    ),
                }
                for row in rows
            ],
        )
        previous_id = rows[-1]["id"]


def downgrade():
    op.drop_column("vacancies", "no_work_experience")
    op.drop_column("vacancies", "category")
