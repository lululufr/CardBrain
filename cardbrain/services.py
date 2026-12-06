"""Wiring of the long-lived services shared by the public (MCP) and admin apps."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

import asyncio

from . import alerts, store
from .alerts import Push
from .analysis import DeckAnalyzer
from .config import Settings
from .db import Database
from .mythic.writer import MythicWriter
from .mythic_ops import MythicOps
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
    push: Push
    mythic: MythicOps

    async def aclose(self) -> None:
        await self.http.aclose()


def build_services(settings: Settings, db: Database, fetcher: Fetcher,
                   transport: httpx.AsyncBaseTransport | None = None, throttle: bool = True) -> Services:
    http = HttpClient(db, transport=transport, throttle=throttle)
    with db.tx() as conn:  # who owns what follows Mythic's collection links, also for data synced before that rule
        store.recompute_ownership(conn)
    scryfall = Scryfall(http)
    spellbook = Spellbook(http)
    enricher = Enricher(db, scryfall, data_dir=settings.data_dir)
    push = Push(db, settings.data_dir, contact=settings.admin_base_url)
    edhrec = Edhrec(http)
    analyzer = DeckAnalyzer(db, scryfall, spellbook)
    async def on_snapshot() -> None:
        with db.tx() as conn:
            created = alerts.evaluate(conn)
        if created:
            await asyncio.to_thread(push.send, created)

    enricher.on_snapshot = on_snapshot
    writer = MythicWriter(settings.data_dir / "mythic-profile", headless=settings.browser_headless,
                          timeout_seconds=max(settings.fetch_timeout_seconds, 45))
    sync = SyncService(db, fetcher, enricher, reader=writer)

    async def push_notes(notes: list[dict]) -> None:
        await asyncio.to_thread(push.send, notes)

    sync.on_notify = push_notes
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
        sync=sync,
        provider=CardBrainOAuthProvider(db, settings),
        push=push,
        mythic=MythicOps(db, writer, analyzer, sync),
    )
