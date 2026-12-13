import logging
from collections import Counter, defaultdict

from jobradar.db import COLLECTION_LOCK, transaction_lock
from jobradar.matching import Matcher
from jobradar.models import utcnow
from jobradar.providers import VacancyProvider
from jobradar.repository import Repository, Stored

log = logging.getLogger(__name__)


class Collector:
    def __init__(self, repo: Repository, provider: VacancyProvider, matcher: Matcher):
        self.repo, self.provider, self.matcher = repo, provider, matcher

    async def run(self, *, force: bool = False) -> dict:
        """Collect, match and store. force ignores per-source intervals, never cooldowns."""
        async with transaction_lock(self.repo.db, COLLECTION_LOCK) as lock:
            if lock is None:
                return {"status": "already_running", "collected": 0, "stored": 0}
            collected = stored = 0
            outcome: dict[str, Counter] = defaultdict(Counter)
            search = getattr(self.provider, "search", None)
            run_id = await self.repo.start_collection(search.queries if search else [])
            notify_at = self.repo.settings.min_relevance_score
            try:
                stream = (
                    self.provider.collect(force=True)
                    if force and getattr(self.provider, "record_outcome", None)
                    else self.provider.collect()
                )
                async for vacancy in stream:
                    collected += 1
                    match = self.matcher.evaluate(vacancy)
                    if match.eligible and match.score >= self.repo.settings.storage_min_score:
                        saved = await self.repo.upsert(vacancy, match)
                        stored += 1
                        counts = outcome[vacancy.source]
                        counts["stored"] += 1
                        if isinstance(saved, Stored) and saved.inserted:
                            counts["new"] += 1
                            counts["duplicates"] += saved.duplicate
                            counts["new_matching"] += (
                                not saved.duplicate and match.score >= notify_at
                            )
                    else:
                        # Only the matcher's fixed reason strings, never post content.
                        reason = (
                            match.reason if not match.eligible else "Балл ниже порога сохранения"
                        )
                        outcome[vacancy.source][f"rejected:{reason}"] += 1
                        await self.repo.deactivate(vacancy.source, vacancy.external_id)
                await self.repo.expire()
                await self.repo.compact()
                result = {"status": "ok", "collected": collected, "stored": stored}
                source_results = getattr(self.provider, "last_results", {})
                if any(value["status"] != "ok" for value in source_results.values()):
                    result["status"] = "partial"
                record = getattr(self.provider, "record_outcome", None)
                if record:
                    await record({source: dict(counts) for source, counts in outcome.items()})
                    result["new_matching"] = sum(c["new_matching"] for c in outcome.values())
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
