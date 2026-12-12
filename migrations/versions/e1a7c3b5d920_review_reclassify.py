"""Re-apply the December 2026 review rules to stored vacancies (data only, no schema change).

* no_work_experience is recomputed: a junior title alone no longer counts as confirmed.
* Active rows that are now recognised as events/courses/resumes, or whose access from
  Kazakhstan was inferred from prose, are deactivated. Rows are never deleted, so saved,
  hidden and notification history (and duplicate suppression) are preserved.
* The Brave request budget and all other settings are untouched.

Revision ID: e1a7c3b5d920
Revises: d6f3a14b902c
"""

import sqlalchemy as sa
from alembic import op

revision = "e1a7c3b5d920"
down_revision = "d6f3a14b902c"
branch_labels = None
depends_on = None


def upgrade():
    from jobradar.experience import accepts_no_work_experience
    from jobradar.matching import location_score
    from jobradar.quality import non_vacancy_reason
    from jobradar.schemas import NormalizedVacancy

    connection = op.get_bind()
    previous_id = 0
    while True:
        rows = (
            connection.execute(
                sa.text(
                    "SELECT id,source,external_id,title,company,location,country,"
                    "employment_format,experience_requirement,description,url,is_active "
                    "FROM vacancies WHERE id > :previous ORDER BY id LIMIT 250"
                ),
                {"previous": previous_id},
            )
            .mappings()
            .all()
        )
        if not rows:
            break
        updates = []
        for row in rows:
            active = row["is_active"]
            if active:
                try:
                    stored = NormalizedVacancy(
                        source=row["source"],
                        external_id=row["external_id"],
                        title=row["title"],
                        company=row["company"],
                        location=row["location"],
                        country=row["country"],
                        employment_format=row["employment_format"],
                        description=row["description"],
                        url=row["url"],
                    )
                    active = (
                        non_vacancy_reason(row["title"], row["description"], row["source"]) is None
                        and location_score(stored) is not None
                    )
                except ValueError:
                    pass  # Keep a row the new rules cannot parse exactly as it was.
            updates.append(
                {
                    "id": row["id"],
                    "active": active,
                    "entry": accepts_no_work_experience(
                        row["title"], row["experience_requirement"], row["description"]
                    ),
                }
            )
        connection.execute(
            sa.text(
                "UPDATE vacancies SET no_work_experience=:entry, is_active=:active WHERE id=:id"
            ),
            updates,
        )
        previous_id = rows[-1]["id"]


def downgrade():
    # Data-only revision: the previous code recomputes these fields on its next upsert.
    pass
