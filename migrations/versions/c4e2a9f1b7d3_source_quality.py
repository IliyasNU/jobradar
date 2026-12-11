"""Cross-source duplicate fingerprint and source authority rank.

Revision ID: c4e2a9f1b7d3
Revises: 9b00d3a21f45
"""

import sqlalchemy as sa
from alembic import op

revision = "c4e2a9f1b7d3"
down_revision = "9b00d3a21f45"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("vacancies", sa.Column("fingerprint", sa.String(length=40), nullable=True))
    op.add_column(
        "vacancies",
        sa.Column("source_rank", sa.SmallInteger(), server_default="3", nullable=False),
    )
    op.create_index("ix_vacancies_fingerprint", "vacancies", ["fingerprint"])
    # Backfill with the same functions the application uses for new rows.
    from jobradar.quality import fingerprint, source_rank

    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, source, title, company, description FROM vacancies")
    ).mappings()
    updates = [
        {
            "id": row["id"],
            "fingerprint": fingerprint(
                row["source"], row["title"], row["company"], row["description"]
            ),
            "rank": source_rank(row["source"]),
        }
        for row in rows
    ]
    if updates:
        connection.execute(
            sa.text(
                "UPDATE vacancies SET fingerprint = :fingerprint, source_rank = :rank "
                "WHERE id = :id"
            ),
            updates,
        )


def downgrade():
    op.drop_index("ix_vacancies_fingerprint", table_name="vacancies")
    op.drop_column("vacancies", "source_rank")
    op.drop_column("vacancies", "fingerprint")
