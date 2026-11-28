"""Wiring of the long-lived services shared by the public (MCP) and admin apps."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .analysis import DeckAnalyzer
from .config import Settings
from .db import Database
from .deckservices import DeckServices
from .enrich import Enricher
from .external.edhrec import Edhrec
from .external.http import HttpClient
from .external.scryfall import Scryfall
from .external.spellbook import Spellbook
from .oauth import CardBrainOAuthProvider
from .sync import Fetcher, SyncService


@dataclass
class Services:
    settings: Settings
    db: Database
    http: HttpClient
    scryfall: Scryfall
    spellbook: Spellbook
    edhrec: Edhrec
    enricher: Enricher
    analyzer: DeckAnalyzer
    decks: DeckServices
    sync: SyncService
    provider: CardBrainOAuthProvider

    async def aclose(self) -> None:
        await self.http.aclose()


def build_services(settings: Settings, db: Database, fetcher: Fetcher,
                   transport: httpx.AsyncBaseTransport | None = None, throttle: bool = True) -> Services:
    http = HttpClient(db, transport=transport, throttle=throttle)
    scryfall = Scryfall(http)
    spellbook = Spellbook(http)
    enricher = Enricher(db, scryfall)
    edhrec = Edhrec(http)
    analyzer = DeckAnalyzer(db, scryfall, spellbook)
    return Services(
        settings=settings,
        db=db,
        http=http,
        scryfall=scryfall,
        spellbook=spellbook,
        edhrec=edhrec,
        enricher=enricher,
        analyzer=analyzer,
        decks=DeckServices(db, analyzer, edhrec, scryfall),
        sync=SyncService(db, fetcher, enricher),
        provider=CardBrainOAuthProvider(db, settings),
    )
