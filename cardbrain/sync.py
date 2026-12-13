"""Synchronisation of registered Mythic Tools links into the local database."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .db import Database, utcnow
from .enrich import Enricher
from .mythic.fetcher import FetchError, FetchResult
from .mythic.links import MythicLink, parse_link
from .mythic.parser import PayloadError, parse_deck_payload, parse_formats_payload, parse_list_payload
from . import alerts, drafts, store, versions

log = logging.getLogger(__name__)


class Fetcher(Protocol):
    async def fetch(self, link: MythicLink) -> FetchResult: ...


class SyncService:
    def __init__(self, db: Database, fetcher: Fetcher, enricher: Enricher | None = None, reader=None):
        self.db = db
        self.fetcher = fetcher
        self.enricher = enricher
        self.reader = reader  # MythicWriter: reads as the logged-in user when a session is configured
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        # Sends the notifications a sync produced (Web Push), wired by services.build_services.
        self.on_notify: Callable[[list[dict[str, Any]]], Awaitable[Any]] | None = None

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
                # What was free in the boxes/binders before, to tell the decks a card they miss just became free.
                known = {r["id"] for r in conn.execute("SELECT id FROM sources WHERE last_synced_at IS NOT NULL")}
                free_before = alerts.free_copies(conn)

            ok = failed = 0
            errors: list[str] = []
            prefetched, mode_note = await self._read_connected(sources)
            for source_id, url in sources:
                try:
                    await self._sync_one(source_id, url, prefetched.get(url))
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
                    (utcnow(), status, ok, failed, "\n".join(([mode_note] if mode_note else []) + errors)[:4000] or None,
                     run_id),
                )
            log.info("sync run %s (%s): %s ok, %s failed", run_id, trigger, ok, failed)
            notes = self._newly_free(free_before, known) if ok else []

        if notes and self.on_notify:
            try:
                await self.on_notify(notes)
            except Exception:  # the notifications are saved in the app anyway
                log.exception("push of the sync notifications failed")

        # Outside the lock: enrichment can take minutes the first time and must not block other syncs.
        if self.enricher and ok:
            try:
                await self.enricher.after_sync()
            except Exception:  # best effort; the sync itself succeeded
                log.exception("Scryfall enrichment after sync failed")
        return int(run_id)

    def _newly_free(self, free_before: dict[str, int], known: set[int]) -> list[dict[str, Any]]:
        try:
            with self.db.tx() as conn:
                return alerts.newly_free_for_decks(conn, free_before, known)
        except Exception:  # an alert must never fail the sync
            log.exception("free cards alert failed")
            return []

    async def _read_connected(self, sources: list[tuple[int, str]]) -> tuple[dict[str, Any], str | None]:
        """Read every source with the Mythic session when there is one; failures fall back to anonymous."""
        if not self.reader or not getattr(self.reader, "configured", False) or not sources:
            return {}, None
        try:
            results = await self.reader.fetch_many([parse_link(url) for _, url in sources])
        except Exception as exc:  # session expired, browser issue…: anonymous reading still works for shared links
            log.warning("connected reading unavailable: %s", exc)
            return {}, f"Lecture connectée impossible ({exc}) : liens partagés lus anonymement."
        good = {url: r for url, r in results.items() if isinstance(r, FetchResult)}
        return good, None

    async def _sync_one(self, source_id: int, url: str, prefetched: FetchResult | None = None) -> None:
        link = parse_link(url)
        result = prefetched or await self.fetcher.fetch(link)
        snapshot = parse_deck_payload(result.payload) if link.kind == "deck" else parse_list_payload(result.payload)
        if prefetched is None:
            # Read anonymously: Mythic only compares a deck with the collection of the signed-in user, so a missing
            # marker means "unknown" here, never "not owned".
            for entry in snapshot.entries:
                if entry.status not in ("owned", "proxy"):
                    entry.status, entry.matches = None, None
        formats = parse_formats_payload(result.formats) if result.formats else {}
        with self.db.tx() as conn:
            if formats:
                store.save_formats(conn, formats)
            store.save_snapshot(conn, source_id, snapshot)
            drafts.follow_mythic(conn, source_id)
            versions.on_sync(conn, source_id)
