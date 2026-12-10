import logging

from jobradar.db import COLLECTION_LOCK, transaction_lock
from jobradar.matching import Matcher
from jobradar.models import utcnow
from jobradar.providers import VacancyProvider
from jobradar.repository import Repository

log = logging.getLogger(__name__)


class Collector:
    def __init__(self, repo: Repository, provider: VacancyProvider, matcher: Matcher):
        self.repo, self.provider, self.matcher = repo, provider, matcher

    async def run(self) -> dict:
        async with transaction_lock(self.repo.db, COLLECTION_LOCK) as lock:
            if lock is None:
                return {"status": "already_running", "collected": 0, "stored": 0}
            collected = stored = 0
            search = getattr(self.provider, "search", None)
            run_id = await self.repo.start_collection(search.queries if search else [])
            try:
                async for vacancy in self.provider.collect():
                    collected += 1
                    match = self.matcher.evaluate(vacancy)
                    if match.eligible and match.score >= self.repo.settings.storage_min_score:
                        await self.repo.upsert(vacancy, match)
                        stored += 1
                    else:
                        await self.repo.deactivate(vacancy.source, vacancy.external_id)
                await self.repo.expire()
                result = {"status": "ok", "collected": collected, "stored": stored}
                source_results = getattr(self.provider, "last_results", {})
                if any(value["status"] != "ok" for value in source_results.values()):
                    result["status"] = "partial"
                await self.repo.finish_collection(run_id, result)
                await self.repo.set_setting("last_successful_collection", utcnow().isoformat())
                await self.repo.set_setting("last_collection_result", result)
                log.info("collection_completed collected=%s stored=%s", collected, stored)
                return result
            except Exception as exc:
                result = {
                    "status": "failed",
                    "collected": collected,
                    "stored": stored,
                    "error_type": type(exc).__name__,
                }
                await self.repo.finish_collection(run_id, result)
                await self.repo.set_setting("last_collection_result", result)
                log.error("collection_failed error_type=%s", type(exc).__name__)
                raise
