from collections.abc import AsyncIterator
from typing import Protocol

from jobradar.schemas import NormalizedVacancy


class VacancyProvider(Protocol):
    def collect(self) -> AsyncIterator[NormalizedVacancy]: ...

    async def refresh(self, external_id: str) -> NormalizedVacancy | None: ...
