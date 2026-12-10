import httpx

from jobradar.collection import Collector
from jobradar.config import Settings
from jobradar.db import Database
from jobradar.matching import Matcher
from jobradar.providers.registry import ProviderRegistry
from jobradar.repository import Repository
from jobradar.search import load_search


class Resources:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = Database(settings)
        self.http = httpx.AsyncClient(follow_redirects=False)
        self.search = load_search(settings)
        self.repo = Repository(self.db, settings)
        self.matcher = Matcher(settings, self.search)
        self.provider = ProviderRegistry(self.http, settings, self.search, self.repo)
        self.collector = Collector(self.repo, self.provider, self.matcher)

    async def close(self) -> None:
        await self.http.aclose()
        await self.db.close()
