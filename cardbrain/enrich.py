"""Background enrichment of the library with Scryfall data.

- oracle data (keywords, EDHREC rank, game changers, prices) for every owned card, daily;
- French names / type lines / rules text, once per card;
- a daily price snapshot of every owned printing, used for price history and trends;
- functional tags (Scryfall Tagger), weekly.
"""

from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any

from .db import Database, utcnow
from .external.http import ExternalError
from .external.scryfall import TAGS, Scryfall, normalize, upsert_oracle_cards

log = logging.getLogger(__name__)

CARD_MAX_AGE_DAYS = 7
TAG_MAX_AGE_DAYS = 7
FRENCH_BATCH = 400


def _float(v: Any) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


class Enricher:
    def __init__(self, db: Database, scryfall: Scryfall, data_dir=None):
        self.db = db
        self.scryfall = scryfall
        self.data_dir = data_dir
        self.running_tags = False
        self.running_french = False
        self.running_backfill = False
        self.on_snapshot = None  # async callback run after each price snapshot (alerts)

    # --- oracle data ---------------------------------------------------------------------------

    async def enrich_library(self, max_age_days: int = CARD_MAX_AGE_DAYS) -> int:
        """Fetch Scryfall oracle data for owned cards that have none or stale data. Returns cards updated."""
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - max_age_days * 86400))
        with self.db.tx() as conn:
            rows = conn.execute(
                "SELECT c.oracle_id, MIN(c.scryfall_id) AS sid FROM cards c "
                "LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
                "WHERE c.oracle_id IS NOT NULL AND (o.oracle_id IS NULL OR o.updated_at < ?) GROUP BY c.oracle_id",
                (cutoff,),
            ).fetchall()
        if not rows:
            return 0
        printing_of = {r["oracle_id"]: r["sid"] for r in rows}
        cards, _missing = await self.scryfall.collection([{"oracle_id": oid} for oid in printing_of])
        found = {c["oracle_id"] for c in cards}

        # Some Mythic oracle ids are unknown to Scryfall (special printings…): look those cards up by
        # printing id instead and store the result under Mythic's oracle id so joins keep working.
        leftovers = [oid for oid in printing_of if oid not in found]
        if leftovers:
            sid_to_oracle = {printing_of[oid]: oid for oid in leftovers}
            raw = await self.scryfall.collection_raw([{"id": printing_of[oid]} for oid in leftovers])
            for raw_card in raw:
                alias = sid_to_oracle.get(raw_card.get("id"))
                if alias:
                    cards.append({**normalize(raw_card), "oracle_id": alias})
        with self.db.tx() as conn:
            upsert_oracle_cards(conn, cards)
        log.info("enriched %s cards from Scryfall (%s via printing id)", len(cards), len(cards) - len(found))
        return len(cards)

    # --- French ---------------------------------------------------------------------------------

    async def fetch_french(self, limit: int = FRENCH_BATCH) -> int:
        """Fill French name/type/text for owned cards (from the owned printing when it is French)."""
        if self.running_french:
            return 0
        self.running_french = True
        try:
            with self.db.tx() as conn:
                # Owned French printings already carry the French name/text (Mythic often lacks the type line,
                # so Scryfall is still asked once per card to complete it).
                conn.execute("""
                    UPDATE oracle_cards SET
                        name_fr = (SELECT c.printed_name FROM cards c WHERE c.oracle_id = oracle_cards.oracle_id
                                   AND c.lang = 'fr' AND c.printed_name IS NOT NULL LIMIT 1),
                        text_fr = COALESCE(text_fr, (SELECT c.printed_text FROM cards c
                                   WHERE c.oracle_id = oracle_cards.oracle_id AND c.lang = 'fr' LIMIT 1))
                    WHERE name_fr IS NULL AND EXISTS (
                        SELECT 1 FROM cards c WHERE c.oracle_id = oracle_cards.oracle_id AND c.lang = 'fr'
                        AND c.printed_name IS NOT NULL)
                """)
                todo = [r[0] for r in conn.execute(
                    "SELECT o.oracle_id FROM oracle_cards o WHERE o.fr_checked_at IS NULL "
                    "AND EXISTS (SELECT 1 FROM cards c WHERE c.oracle_id = o.oracle_id) LIMIT ?", (limit,))]
            done = 0
            for oid in todo:
                try:
                    fr = await self.scryfall.french(oid)
                except ExternalError as exc:
                    log.warning("French lookup stopped: %s", exc)
                    break
                with self.db.tx() as conn:
                    # Keep the owned French printed name if Scryfall has none.
                    conn.execute(
                        "UPDATE oracle_cards SET name_fr = COALESCE(?, name_fr), type_line_fr = COALESCE(?, type_line_fr), "
                        "text_fr = COALESCE(?, text_fr), image_fr = COALESCE(?, image_fr), fr_checked_at = ? "
                        "WHERE oracle_id = ?",
                        ((fr or {}).get("name_fr"), (fr or {}).get("type_line_fr"), (fr or {}).get("text_fr"),
                         (fr or {}).get("image_fr"), utcnow(), oid),
                    )
                done += 1
            if done:
                log.info("French text fetched for %s cards", done)
            return done
        finally:
            self.running_french = False

    # --- prices ---------------------------------------------------------------------------------

    async def snapshot_prices(self, day: str | None = None) -> int:
        """Record today's price of every owned printing and the total library value."""
        day = day or date.today().isoformat()
        with self.db.tx() as conn:
            ids = [r[0] for r in conn.execute("SELECT DISTINCT scryfall_id FROM entries")]
        if not ids:
            return 0
        raw = await self.scryfall.collection_raw([{"id": i} for i in ids], ttl=None)  # never cached
        rows = []
        for card in raw:
            prices = card.get("prices") or {}
            rows.append((card.get("id"), day, _float(prices.get("eur")), _float(prices.get("eur_foil")),
                         _float(prices.get("usd")), _float(prices.get("usd_foil"))))
        with self.db.tx() as conn:
            conn.executemany(
                "INSERT INTO price_history (scryfall_id, day, eur, eur_foil, usd, usd_foil) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (scryfall_id, day) DO UPDATE SET eur = excluded.eur, eur_foil = excluded.eur_foil, "
                "usd = excluded.usd, usd_foil = excluded.usd_foil",
                rows,
            )
            record_value(conn, day)
            wish = [r[0] for r in conn.execute("SELECT oracle_id FROM wishlist")]
        log.info("price snapshot %s: %s printings", day, len(rows))
        if wish:  # wishlist cards are usually not owned: refresh their (cheapest printing) price too
            cards, _ = await self.scryfall.collection([{"oracle_id": o} for o in wish])
            with self.db.tx() as conn:
                upsert_oracle_cards(conn, cards)
        if self.on_snapshot:
            try:
                await self.on_snapshot()
            except Exception:
                log.exception("price alerts failed")
        return len(rows)

    # --- MTGJSON backfill ----------------------------------------------------------------------

    async def backfill_history(self, data_dir) -> dict[str, Any]:
        import asyncio

        from .mtgjson import backfill

        if self.running_backfill:
            return {"running": True}
        self.running_backfill = True
        try:
            return await asyncio.to_thread(backfill, self.db, data_dir)
        finally:
            self.running_backfill = False


    # --- tags -----------------------------------------------------------------------------------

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

    # --- orchestration --------------------------------------------------------------------------

    async def after_sync(self) -> None:
        """Steps run after each Mythic sync (French names last: slow the first time)."""
        for step in (self.enrich_library, self.snapshot_prices, self.fetch_french):
            try:
                await step()
            except ExternalError as exc:
                log.warning("%s failed: %s", step.__name__, exc)

    async def daily(self) -> None:
        await self.after_sync()
        if self.data_dir is not None:
            with self.db.tx() as conn:
                done = conn.execute("SELECT 1 FROM app_settings WHERE key = 'mtgjson_backfill'").fetchone()
                owned = conn.execute("SELECT 1 FROM entries LIMIT 1").fetchone()
            if owned and not done:
                try:
                    await self.backfill_history(self.data_dir)
                except Exception:
                    log.exception("MTGJSON backfill failed (will retry tomorrow)")
        await self.refresh_tags()

    def status(self) -> dict[str, Any]:
        with self.db.tx() as conn:
            oracle = conn.execute("SELECT COUNT(*) FROM oracle_cards").fetchone()
            owned_missing = conn.execute(
                "SELECT COUNT(DISTINCT c.oracle_id) FROM cards c LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
                "WHERE o.oracle_id IS NULL").fetchone()[0]
            french = conn.execute(
                "SELECT COUNT(*) FILTER (WHERE name_fr IS NOT NULL), COUNT(*) FILTER (WHERE fr_checked_at IS NULL) "
                "FROM oracle_cards o WHERE EXISTS (SELECT 1 FROM cards c WHERE c.oracle_id = o.oracle_id)").fetchone()
            tags = conn.execute("SELECT COUNT(*), MIN(refreshed_at), SUM(card_count) FROM tag_refresh").fetchone()
            prices = conn.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM value_history").fetchone()
        return {
            "oracle_cards": oracle[0],
            "owned_without_scryfall_data": owned_missing,
            "french_names": french[0],
            "french_pending": french[1],
            "tags_refreshed": tags[0],
            "tags_total": len(TAGS),
            "tags_oldest_refresh": time.strftime("%Y-%m-%d %H:%M", time.localtime(tags[1])) if tags[1] else None,
            "tag_links": tags[2] or 0,
            "tags_running": self.running_tags,
            "price_days": prices[0],
            "price_history_since": prices[1],
            "last_price_snapshot": prices[2],
        }


def record_value(conn, day: str) -> None:
    """Total library value for one day, from that day's prices (Mythic price as fallback)."""
    from .prices import UNIT_PRICE_SQL

    row = conn.execute(f"""
        SELECT ROUND(SUM(e.copies_here * COALESCE({UNIT_PRICE_SQL}, 0)), 2) AS value,
               SUM(e.copies_here) AS copies, COUNT(DISTINCT COALESCE(c.oracle_id, c.name)) AS uniq
        FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id
        LEFT JOIN price_history ph ON ph.scryfall_id = e.scryfall_id AND ph.day = ?
        WHERE e.copies_here > 0
    """, (day,)).fetchone()
    conn.execute(
        "INSERT INTO value_history (day, value_eur, copies, unique_cards) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (day) DO UPDATE SET value_eur = excluded.value_eur, copies = excluded.copies, "
        "unique_cards = excluded.unique_cards",
        (day, row["value"] or 0, row["copies"] or 0, row["uniq"] or 0),
    )
