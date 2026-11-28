"""Synchronisation of registered Mythic Tools links into the local database."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from .db import Database, utcnow
from .enrich import Enricher
from .mythic.fetcher import FetchError, FetchResult
from .mythic.links import MythicLink, parse_link
from .mythic.parser import PayloadError, parse_deck_payload, parse_formats_payload, parse_list_payload
from . import store

log = logging.getLogger(__name__)


class Fetcher(Protocol):
    async def fetch(self, link: MythicLink) -> FetchResult: ...


class SyncService:
    def __init__(self, db: Database, fetcher: Fetcher, enricher: Enricher | None = None):
        self.db = db
        self.fetcher = fetcher
        self.enricher = enricher
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def start_background(self, source_ids: list[int] | None = None, trigger: str = "manual") -> bool:
        """Launch a sync without waiting. Returns False if a full sync is already running."""
        if source_ids is None and self.running:
            return False
        task = asyncio.create_task(self.run(source_ids, trigger))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def run(self, source_ids: list[int] | None = None, trigger: str = "manual") -> int:
        """Sync the given sources (all when None). Runs are serialized. Returns the run id."""
        async with self._lock:
            with self.db.tx() as conn:
                run_id = conn.execute(
                    "INSERT INTO sync_runs (trigger, started_at) VALUES (?, ?)", (trigger, utcnow())
                ).lastrowid
                query = "SELECT id, url FROM sources"
                params: tuple = ()
                if source_ids is not None:
                    query += f" WHERE id IN ({', '.join('?' * len(source_ids))})"
                    params = tuple(source_ids)
                sources = [(r["id"], r["url"]) for r in conn.execute(query + " ORDER BY id", params)]

            ok = failed = 0
            errors: list[str] = []
            for source_id, url in sources:
                try:
                    await self._sync_one(source_id, url)
                    ok += 1
                except (FetchError, PayloadError) as exc:
                    failed += 1
                    errors.append(f"{url}: {exc}")
                    with self.db.tx() as conn:
                        store.mark_source_error(conn, source_id, str(exc))
                except Exception as exc:  # unexpected: keep going with the other sources
                    log.exception("sync failed for %s", url)
                    failed += 1
                    errors.append(f"{url}: erreur interne ({exc.__class__.__name__})")
                    with self.db.tx() as conn:
                        store.mark_source_error(conn, source_id, f"Erreur interne : {exc}")

            status = "ok" if failed == 0 else ("partial" if ok else "error")
            with self.db.tx() as conn:
                conn.execute(
                    "UPDATE sync_runs SET finished_at = ?, status = ?, sources_ok = ?, sources_failed = ?, message = ? "
                    "WHERE id = ?",
                    (utcnow(), status, ok, failed, "\n".join(errors)[:4000] or None, run_id),
                )
            log.info("sync run %s (%s): %s ok, %s failed", run_id, trigger, ok, failed)

        # Outside the lock: enrichment can take minutes the first time and must not block other syncs.
        if self.enricher and ok:
            try:
                await self.enricher.after_sync()
            except Exception:  # best effort; the sync itself succeeded
                log.exception("Scryfall enrichment after sync failed")
        return int(run_id)

    async def _sync_one(self, source_id: int, url: str) -> None:
        link = parse_link(url)
        result = await self.fetcher.fetch(link)
        snapshot = parse_deck_payload(result.payload) if link.kind == "deck" else parse_list_payload(result.payload)
        formats = parse_formats_payload(result.formats) if result.formats else {}
        with self.db.tx() as conn:
            if formats:
                store.save_formats(conn, formats)
            store.save_snapshot(conn, source_id, snapshot)
