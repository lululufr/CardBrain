"""One-off backfill of ~90 days of daily prices from MTGJSON (AllPrices), for the owned printings.

MTGJSON publishes the last 90 days of Cardmarket (EUR) and TCGplayer (USD) prices for every printing,
keyed by its own uuid; cardIdentifiers.csv maps those uuids to Scryfall ids. Both files are streamed
(xz-compressed, ~60 MB in total) so memory stays low even on a small container.
"""

from __future__ import annotations

import csv
import logging
import lzma
import tempfile
from pathlib import Path
from typing import Any

import httpx

from .db import Database, utcnow
from .external.http import USER_AGENT

log = logging.getLogger(__name__)

BASE = "https://mtgjson.com/api/v5"


def _download(client: httpx.Client, url: str, dest: Path) -> None:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with dest.open("wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)


def _uuid_map(path: Path, wanted: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    with lzma.open(path, "rt", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            sid = row.get("scryfallId")
            if sid in wanted:
                out[row["uuid"]] = sid
    return out


def _price_rows(path: Path, uuids: dict[str, str]) -> list[tuple[Any, ...]]:
    import ijson

    rows: dict[tuple[str, str], list[float | None]] = {}
    with lzma.open(path, "rb") as fh:
        for uuid, prices in ijson.kvitems(fh, "data", use_float=True):
            sid = uuids.get(uuid)
            if not sid:
                continue
            paper = prices.get("paper") or {}
            sources = (
                (0, paper.get("cardmarket", {}).get("retail", {}).get("normal", {})),
                (1, paper.get("cardmarket", {}).get("retail", {}).get("foil", {})),
                (2, paper.get("tcgplayer", {}).get("retail", {}).get("normal", {})),
                (3, paper.get("tcgplayer", {}).get("retail", {}).get("foil", {})),
            )
            for idx, series in sources:
                for day, value in (series or {}).items():
                    rows.setdefault((sid, day), [None, None, None, None])[idx] = value
    return [(sid, day, *vals) for (sid, day), vals in rows.items()]


def backfill(db: Database, data_dir: Path) -> dict[str, Any]:
    """Blocking: run in a thread. Never overwrites a day already recorded from Scryfall."""
    from .enrich import record_value

    with db.tx() as conn:
        wanted = {r[0] for r in conn.execute("SELECT DISTINCT scryfall_id FROM entries")}
    if not wanted:
        return {"printings": 0, "rows": 0}
    with tempfile.TemporaryDirectory(dir=data_dir) as tmp, httpx.Client(
        headers={"User-Agent": USER_AGENT}, timeout=httpx.Timeout(120, connect=20), follow_redirects=True,
    ) as client:
        ids_path, prices_path = Path(tmp) / "ids.csv.xz", Path(tmp) / "prices.json.xz"
        log.info("MTGJSON: downloading identifiers")
        _download(client, f"{BASE}/csv/cardIdentifiers.csv.xz", ids_path)
        uuids = _uuid_map(ids_path, wanted)
        log.info("MTGJSON: downloading prices for %s printings", len(uuids))
        _download(client, f"{BASE}/AllPrices.json.xz", prices_path)
        rows = _price_rows(prices_path, uuids)
    with db.tx() as conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO price_history (scryfall_id, day, eur, eur_foil, usd, usd_foil) VALUES (?, ?, ?, ?, ?, ?)",
            rows)
        inserted = conn.total_changes - before
        days = [r[0] for r in conn.execute(
            "SELECT DISTINCT day FROM price_history WHERE day NOT IN (SELECT day FROM value_history) ORDER BY day")]
        for day in days:
            record_value(conn, day)
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('mtgjson_backfill', ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (utcnow(),))
    log.info("MTGJSON: %s price rows added, %s days of collection value rebuilt", inserted, len(days))
    return {"printings": len(uuids), "rows": inserted, "days": len(days)}
