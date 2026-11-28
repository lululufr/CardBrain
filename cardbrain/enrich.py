"""Background enrichment of the library with Scryfall data (keywords, EDHREC rank, prices, tags)."""

from __future__ import annotations

import logging
import time
from typing import Any

from .db import Database
from .external.http import ExternalError
from .external.scryfall import TAGS, Scryfall, upsert_oracle_cards

log = logging.getLogger(__name__)

CARD_MAX_AGE_DAYS = 7
TAG_MAX_AGE_DAYS = 7


class Enricher:
    def __init__(self, db: Database, scryfall: Scryfall):
        self.db = db
        self.scryfall = scryfall
        self.running_tags = False

    async def enrich_library(self, max_age_days: int = CARD_MAX_AGE_DAYS) -> int:
        """Fetch Scryfall oracle data for owned cards that have none or stale data. Returns cards updated."""
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - max_age_days * 86400))
        with self.db.tx() as conn:
            ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT c.oracle_id FROM cards c LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
                "WHERE c.oracle_id IS NOT NULL AND (o.oracle_id IS NULL OR o.updated_at < ?)", (cutoff,))]
        if not ids:
            return 0
        cards, _missing = await self.scryfall.collection([{"oracle_id": i} for i in ids])
        with self.db.tx() as conn:
            upsert_oracle_cards(conn, cards)
        log.info("enriched %s cards from Scryfall", len(cards))
        return len(cards)

    async def refresh_tags(self, force: bool = False, max_age_days: int = TAG_MAX_AGE_DAYS) -> dict[str, int]:
        """Refresh stale functional tags (one paginated Scryfall search per tag)."""
        if self.running_tags:
            return {}
        self.running_tags = True
        done: dict[str, int] = {}
        try:
            with self.db.tx() as conn:
                # Drop tags that are no longer part of the curated list.
                marks = ", ".join("?" * len(TAGS))
                conn.execute(f"DELETE FROM card_tags WHERE tag NOT IN ({marks})", list(TAGS))
                conn.execute(f"DELETE FROM tag_refresh WHERE tag NOT IN ({marks})", list(TAGS))
                fresh = {r["tag"]: r["refreshed_at"] for r in conn.execute("SELECT * FROM tag_refresh")}
            for tag in TAGS:
                if not force and fresh.get(tag, 0) > time.time() - max_age_days * 86400:
                    continue
                try:
                    ids = await self.scryfall.oracle_ids_for_query(f"otag:{tag} game:paper")
                except ExternalError as exc:
                    log.warning("tag %s: %s", tag, exc)
                    continue
                with self.db.tx() as conn:
                    conn.execute("DELETE FROM card_tags WHERE tag = ?", (tag,))
                    conn.executemany("INSERT OR IGNORE INTO card_tags (tag, oracle_id) VALUES (?, ?)",
                                     [(tag, i) for i in ids])
                    conn.execute(
                        "INSERT INTO tag_refresh (tag, refreshed_at, card_count) VALUES (?, ?, ?) "
                        "ON CONFLICT (tag) DO UPDATE SET refreshed_at = excluded.refreshed_at, "
                        "card_count = excluded.card_count",
                        (tag, time.time(), len(ids)),
                    )
                done[tag] = len(ids)
                log.info("tag %s: %s cards", tag, len(ids))
        finally:
            self.running_tags = False
        return done

    async def daily(self) -> None:
        try:
            await self.enrich_library()
        except ExternalError as exc:
            log.warning("Scryfall enrichment failed: %s", exc)
        await self.refresh_tags()

    def status(self) -> dict[str, Any]:
        with self.db.tx() as conn:
            oracle = conn.execute("SELECT COUNT(*), MIN(updated_at), MAX(updated_at) FROM oracle_cards").fetchone()
            owned_missing = conn.execute(
                "SELECT COUNT(DISTINCT c.oracle_id) FROM cards c LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
                "WHERE o.oracle_id IS NULL").fetchone()[0]
            tags = conn.execute("SELECT COUNT(*), MIN(refreshed_at), SUM(card_count) FROM tag_refresh").fetchone()
        return {
            "oracle_cards": oracle[0],
            "owned_without_scryfall_data": owned_missing,
            "tags_refreshed": tags[0],
            "tags_total": len(TAGS),
            "tags_oldest_refresh": time.strftime("%Y-%m-%d %H:%M", time.localtime(tags[1])) if tags[1] else None,
            "tag_links": tags[2] or 0,
            "tags_running": self.running_tags,
        }
