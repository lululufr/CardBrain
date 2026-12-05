"""Write-side persistence for sources and synced snapshots."""

from __future__ import annotations

import json

import sqlite3

from .db import utcnow
from .mythic.links import MythicLink
from .mythic.parser import CardData, Snapshot, dumps

_CARD_COLUMNS = (
    "scryfall_id", "oracle_id", "name", "printed_name", "lang", "mana_cost", "cmc", "type_line",
    "printed_type_line", "oracle_text", "printed_text", "colors", "color_identity", "power",
    "toughness", "loyalty", "defense", "rarity", "set_code", "set_name", "collector_number",
    "layout", "legalities", "produced_mana", "game_changer", "card_faces", "image_url",
    "price_eur", "price_usd", "updated_at",
)
_UPSERT_CARD = (
    f"INSERT INTO cards ({', '.join(_CARD_COLUMNS)}) VALUES ({', '.join('?' * len(_CARD_COLUMNS))}) "
    "ON CONFLICT (scryfall_id) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in _CARD_COLUMNS if c != "scryfall_id")
)


def add_source(conn: sqlite3.Connection, link: MythicLink) -> tuple[int, bool]:
    """Insert a source; returns (id, created)."""
    row = conn.execute("SELECT id FROM sources WHERE url = ?", (link.url,)).fetchone()
    if row:
        return row["id"], False
    cur = conn.execute(
        "INSERT INTO sources (url, kind, user_code, item_code, created_at) VALUES (?, ?, ?, ?, ?)",
        (link.url, link.kind, link.user_code, link.item_code, utcnow()),
    )
    return int(cur.lastrowid), True


def delete_source(conn: sqlite3.Connection, source_id: int) -> None:
    conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    # Drop printings no longer referenced by any source.
    conn.execute("DELETE FROM cards WHERE scryfall_id NOT IN (SELECT DISTINCT scryfall_id FROM entries)")
    recompute_ownership(conn)


def recompute_ownership(conn: sqlite3.Connection) -> None:
    """Mythic Tools is the source of truth for what the user owns: fill entries.copies_here, the copies of the
    user's collection physically at that place.

    - A deck card is owned only when Mythic links it to a collection copy (its marker is "owned"): copies_here =
      linked copies. An unlinked deck card is only planned (proxy, free in a binder, in another deck, to buy).
    - A box/binder lists every copy the user owns, those used by a deck included (unless the user hides them):
      copies_here = its copies that no deck has taken. A copy taken by a deck is counted once, in the deck.
    """
    rows = conn.execute(
        "SELECT e.id, s.kind, e.quantity, e.holdings, e.linked, COALESCE(e.linked_qty, 0) AS linked_qty "
        "FROM entries e JOIN sources s ON s.id = e.source_id").fetchall()
    holder: dict[int, int] = {}  # collection copy (Mythic holding id) -> binder entry listing it
    for r in rows:
        if r["kind"] == "list":
            for holding in json.loads(r["holdings"]) if r["holdings"] else []:
                holder.setdefault(holding, r["id"])
    taken: dict[int, int] = {}  # binder entry -> copies some deck has taken
    updates = []
    for r in rows:
        if r["kind"] == "deck":
            linked = json.loads(r["linked"]) if r["linked"] else []
            for holding in linked[:r["linked_qty"]]:
                if holding in holder:
                    taken[holder[holding]] = taken.get(holder[holding], 0) + 1
            updates.append((r["linked_qty"], r["id"]))
    for r in rows:
        if r["kind"] == "list":
            updates.append((max(0, r["quantity"] - taken.get(r["id"], 0)), r["id"]))
    conn.executemany("UPDATE entries SET copies_here = ? WHERE id = ?", updates)


def _card_row(card: CardData, now: str) -> tuple:
    values = {
        **card.__dict__,
        "legalities": dumps(card.legalities),
        "card_faces": dumps(card.card_faces),
        "game_changer": int(card.game_changer),
        "updated_at": now,
    }
    return tuple(values[c] for c in _CARD_COLUMNS)


def save_snapshot(conn: sqlite3.Connection, source_id: int, snap: Snapshot) -> None:
    now = utcnow()
    seen: set[str] = set()
    for entry in snap.entries:
        if entry.card.scryfall_id not in seen:
            seen.add(entry.card.scryfall_id)
            conn.execute(_UPSERT_CARD, _card_row(entry.card, now))

    conn.execute("DELETE FROM entries WHERE source_id = ?", (source_id,))
    conn.executemany(
        "INSERT INTO entries (source_id, board, scryfall_id, quantity, finish, condition, lang, remote_entry_id, "
        "holdings, linked, linked_qty, linked_from, collection_status, collection_matches) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (source_id, e.board, e.card.scryfall_id, e.quantity, e.finish, e.condition, e.lang, e.remote_entry_id,
             json.dumps(e.holdings) if e.holdings else None, json.dumps(e.linked) if e.linked else None,
             e.linked_qty or 0, e.linked_from, e.status, dumps(e.matches))
            for e in snap.entries
        ],
    )

    conn.execute("DELETE FROM decks WHERE source_id = ?", (source_id,))
    if snap.deck:
        d = snap.deck
        format_name = d.format_name
        if d.format_id is not None:
            row = conn.execute("SELECT name FROM formats WHERE id = ?", (d.format_id,)).fetchone()
            format_name = row["name"] if row else format_name
        conn.execute(
            "INSERT INTO decks (source_id, remote_id, name, format_id, format_name, colors, commander_oracle_id, "
            "partner_oracle_id, companion_oracle_id, description, privacy, bracket, remote_updated_at, stats, games) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (source_id, d.remote_id, d.name, d.format_id, format_name, d.colors, d.commander_oracle_id,
             d.partner_oracle_id, d.companion_oracle_id, d.description, d.privacy, dumps(d.bracket),
             d.remote_updated_at, dumps(d.stats), dumps(d.games)),
        )

    conn.execute(
        "UPDATE sources SET name = ?, remote_user_id = ?, remote_id = ?, status = 'ok', last_error = NULL, "
        "last_synced_at = ?, card_count = ? WHERE id = ?",
        (snap.name, snap.remote_user_id, snap.remote_id, now, snap.card_count, source_id),
    )
    _snapshot(conn, source_id, snap, now)
    # Printings that left every source.
    conn.execute("DELETE FROM cards WHERE scryfall_id NOT IN (SELECT DISTINCT scryfall_id FROM entries)")
    recompute_ownership(conn)


def _snapshot(conn: sqlite3.Connection, source_id: int, snap: Snapshot, now: str) -> None:
    """Keep the source contents whenever they change, for deck history and collection changes."""
    import hashlib
    import json

    counts: dict[tuple[str, str], int] = {}
    for e in snap.entries:
        key = (e.board, e.card.name)
        counts[key] = counts.get(key, 0) + e.quantity
    content = sorted([board, name, qty] for (board, name), qty in counts.items())
    raw = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    signature = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    last = conn.execute("SELECT signature FROM source_snapshots WHERE source_id = ? ORDER BY id DESC LIMIT 1",
                        (source_id,)).fetchone()
    if not last or last["signature"] != signature:
        conn.execute("INSERT INTO source_snapshots (source_id, taken_at, signature, content) VALUES (?, ?, ?, ?)",
                     (source_id, now, signature, raw))


def mark_source_error(conn: sqlite3.Connection, source_id: int, message: str) -> None:
    conn.execute(
        "UPDATE sources SET status = 'error', last_error = ? WHERE id = ?", (message[:500], source_id)
    )


def save_formats(conn: sqlite3.Connection, formats: dict[int, str]) -> None:
    conn.executemany(
        "INSERT INTO formats (id, name) VALUES (?, ?) ON CONFLICT (id) DO UPDATE SET name = excluded.name",
        list(formats.items()),
    )
